# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
PlotThread, PlotArc, StoryThread and related models for evennia_plots.

Players call a ``PlotThread`` a **plot**: a named narrative container linking
Scenes, board Posts, CalendarEvents, and Lore entries into a storyline. Plot
arcs are higher-level staff-only containers grouping multiple plots. A
``StoryThread`` is what players call a **thread**: an open question, problem
or lead inside one plot ("Investigate the drowned bell").

The Python names predate that vocabulary and stay until 1.0, so partner
contribs that look up ``PlotThread`` by name keep finding the plot. The thread
model is deliberately not called ``PlotThread``.

Design notes:

- plot_number / arc_number are globally auto-incrementing (never reuse) so
  players and staff can reference any plot or arc by a short, stable ID.
  StoryThread.number counts within its plot (``#12.3``).
- PlotOwner rows say who runs a plot. They are separate from PlotParticipant,
  which decides who receives the conclusion bonus, so ownership never pays XP.
- A held thread is one whose answer the owners already know. Its optional
  sealed answer is readable by owners and staff only until it is revealed.
- Threads have no effect on XP.
- description is a brief tagline (max 500 chars). Evolving narrative detail
  lives in append-only PlotUpdate blocks.
- IC PlotUpdate blocks are public (per-thread privacy rules). OOC blocks are
  restricted to participants, invited characters, and staff.
- bonus_xp_computed is filled on conclusion (0–5 XP); awarded by the XP batch
  (registered via XP_COLLECTORS in your settings).
- All ObjectDB FKs pair with a denormalized *_name CharField.
- PlotTag supports staff-defined major tags ("Magic", "Politics") and
  free-form player-created minor tags ("The Reavers", "Flamescales").

Bridge models included here (forced relocate from the hub's links layer):

- ScenePlotLink    — Scene (integer soft-ref) ↔ PlotThread
- PlotCalendarLink — PlotThread ↔ CalendarEvent (integer soft-ref)
- PlotBoardLink    — PlotThread ↔ board Post (integer soft-ref + is_ic_post)
- PlotBonusCredit  — per-(thread, character) XP-eligibility row
"""  # noqa: RUF002

import logging
from datetime import timedelta
from decimal import Decimal
from time import sleep
from typing import NamedTuple

from django.core.exceptions import PermissionDenied
from django.core.validators import MinValueValidator
from django.db import DEFAULT_DB_ALIAS, OperationalError, connections, models, router, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import F, Max, Q
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.text import normalize_newlines

from evennia_links import AbstractAuthoredLink, AbstractVersion
from evennia_plots import signals as plot_signals
from evennia_plots.permissions import is_plot_staff

logger = logging.getLogger("evennia")


def _setting_on(name):
    from django.conf import settings

    return bool(getattr(settings, name, False))


def with_topic_plot_writer(plot, write):
    from evennia_links.topics import producer_unit

    using = router.db_for_write(type(plot), instance=plot)
    with producer_unit(using):
        return with_plot_writer(plot.pk, write, using=using)


def lock_plot_parents(plot_ids, using):
    """Reserve all affected plot parents in one deterministic order."""
    ids = sorted(set(plot_ids))
    plots = PlotThread.objects.using(using)
    if connections[using].vendor == "sqlite":
        plots.filter(pk__in=ids).update(status=F("status"))
    return {plot_id: plots.select_for_update().get(pk=plot_id) for plot_id in ids}


def with_plot_writer(plot_id, write, *, using=None):
    """Run a source mutation under the same parent-first writer guard."""
    return with_plot_writers((plot_id,), lambda plots: write(plots[plot_id]), using=using)


def with_plot_writers(plot_ids, write, *, using=None):
    """Reserve the SQLite writer, then acquire the full set of parents in PK order."""
    using = using or router.db_for_write(PlotThread) or DEFAULT_DB_ALIAS
    return _as_writer(using, lambda: write(lock_plot_parents(plot_ids, using)))


def _as_writer(using, body):
    """Run *body* in a transaction, retrying while another SQLite writer holds the database."""
    for attempt in range(3):
        try:
            with transaction.atomic(using=using):
                return body()
        except OperationalError as exc:
            if (
                transaction.get_connection(using).in_atomic_block
                or connections[using].vendor != "sqlite"
                or "locked" not in str(exc).lower()
                or attempt == 2
            ):
                raise
            sleep(0.025 * (attempt + 1))


def _story_thread_mute_schema_ready(using):
    """Check mute storage on an explicit alias without relying on model routing."""
    connection = connections[using]
    key = ("evennia_plots", "0009_storythreadmute")
    cache = getattr(connection, "_plots_mute_schema_checked", {})
    connection.ensure_connection()
    if cache.get(key) is connection.connection:
        return True
    if key not in MigrationRecorder(connection).applied_migrations():
        return False
    if StoryThreadMute._meta.db_table not in connection.introspection.table_names():
        raise RuntimeError("evennia_plots mute migration is applied but mute storage is missing")
    connection._plots_mute_schema_checked = {**cache, key: connection.connection}
    return True


def _cascade_story_thread_mutes(collector, field, sub_objs, using):
    """Cascade mutes only when their additive migration exists on this DB."""
    if router.allow_migrate_model(using, field.model) and _story_thread_mute_schema_ready(using):
        models.CASCADE(collector, field, sub_objs, using)


_cascade_story_thread_mutes.lazy_sub_objs = True


# ---------------------------------------------------------------------------
# PlotTag
# ---------------------------------------------------------------------------


class PlotTag(models.Model):
    """A tag applied to PlotThreads and PlotArcs.

    Major tags (is_major=True) are staff-defined and provide a canonical
    thematic taxonomy (e.g. "Magic", "Politics", "Religion"). Minor tags
    are player-created free-form labels.

    Tag creation is implicit: the create command creates the tag if it does
    not already exist. Staff can flag a tag as major.
    """

    name = models.CharField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="Tag name. Case-insensitive uniqueness enforced at the command layer.",
    )
    is_major = models.BooleanField(
        default=False,
        help_text="Major tags are staff-defined. Minor tags are player-created.",
    )
    created_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Character who created the tag.",
    )
    created_by_name = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_major", "name"]  # noqa: RUF012

    def __str__(self):
        kind = "Major" if self.is_major else "Minor"
        return f"[{kind}] {self.name}"


# ---------------------------------------------------------------------------
# PlotArc (defined before PlotThread so PlotThread can FK to it)
# ---------------------------------------------------------------------------


class ArcPlots(NamedTuple):
    """The plots concluding an arc would end. Compares equal while they're the same plots."""

    concluding: tuple = ()
    archiving: tuple = ()
    no_bonus: bool = False  # active plots would conclude at a 0x plot bonus


class ArcOutcome(NamedTuple):
    """What concluding an arc did to its plots."""

    concluded: list
    archived: list
    failed: list
    changed: list  # left alone: activated, or made proposed again, before their turn


class ArcPlotsChanged(Exception):
    """The arc's plots are no longer the ones staff agreed to end."""

    def __init__(self, plots):
        super().__init__("The plots in this arc have changed.")
        self.plots = plots


class PlotArc(models.Model):
    """A higher-level container grouping multiple PlotThreads into a storyline.

    Staff-only creation. Not required for player-driven thread connections
    (use ThreadLink for sequel/related links instead).

    Arc narrative detail lives in append-only PlotUpdate blocks. The
    description field is a brief tagline only.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        CONCLUDED = "concluded", "Concluded"
        ARCHIVED = "archived", "Archived"

    class ArcType(models.TextChoices):
        STORY = "story", "Story"
        DOWNTIME = "downtime", "Downtime"

    arc_number = models.PositiveIntegerField(
        unique=True,
        help_text="Auto-incremented globally. Used as the human-readable arc ID.",
    )
    name = models.CharField(max_length=255, db_index=True)
    description = models.CharField(
        max_length=500,
        blank=True,
        help_text="Brief tagline. Evolving narrative detail lives in PlotUpdate blocks.",
    )
    tags = models.ManyToManyField(PlotTag, blank=True, related_name="arcs")
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    creator = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Staff member who created the arc.",
    )
    creator_name = models.CharField(max_length=255, blank=True)
    arc_type = models.CharField(
        max_length=12,
        choices=ArcType.choices,
        default=ArcType.STORY,
        db_index=True,
    )
    is_current = models.BooleanField(
        default=False,
        help_text="Exactly one arc may be current at a time (partial unique constraint).",
    )
    # Per-arc XP multiplier overrides. NULL = use type default.
    # STORY default = 1.0 for all sources; DOWNTIME default = 0.0 for all.
    _xp_mult_validators = [MinValueValidator(Decimal("0"))]  # noqa: RUF012
    xp_mult_rp_session = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=_xp_mult_validators,
        help_text="XP multiplier for RP session awards. Blank = type default.",
    )
    xp_mult_cutscene = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=_xp_mult_validators,
        help_text="XP multiplier for cutscene post awards. Blank = type default.",
    )
    xp_mult_lore = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=_xp_mult_validators,
        help_text="XP multiplier for lore contribution awards. Blank = type default.",
    )
    xp_mult_thread_bonus = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=_xp_mult_validators,
        help_text="XP multiplier for the plot conclusion bonus. Blank = type default.",
    )
    # Seam for a future IC-channel session collector. NULL = type default.
    xp_mult_rp_channel_session = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=_xp_mult_validators,
        help_text="XP multiplier for IC-channel session awards. Blank = type default.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    concluded_at = models.DateTimeField(null=True, blank=True)
    ends_on = models.DateField(
        null=True,
        blank=True,
        verbose_name="planned end date",
        help_text=(
            "Optional. Shown on the arc and its plots until the arc concludes. "
            "Nothing happens on this date."
        ),
    )

    class Meta:
        ordering = ["-created_at"]  # noqa: RUF012
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=["is_current"],
                condition=Q(is_current=True),
                name="evennia_plots_plotarc_one_current_global",
            )
        ]

    def __str__(self):
        return f"Arc #{self.arc_number}: {self.name}"

    @property
    def pauses_xp(self):
        """True when this arc type suppresses XP gain (Downtime arcs only).

        UI intent signal for banners/badges. The behavioral gate is
        get_xp_multiplier() / resolve_xp_multiplier() from evennia_plots.integrations.gating.
        """
        return self.arc_type == self.ArcType.DOWNTIME

    @property
    def ends_notice(self):
        """Return "Arc ends 15 January 2027" while the arc is active and has a date, else ""."""
        if self.ends_on is None or self.status != self.Status.ACTIVE:
            return ""
        return f"Arc ends {date_format(self.ends_on, 'j F Y')}"

    # ------------------------------------------------------------------
    # XP multiplier resolution
    # ------------------------------------------------------------------

    XP_SOURCES = (
        "rp_session",
        "cutscene",
        "lore",
        "thread_bonus",
        "rp_channel_session",
    )

    XP_SOURCE_LABELS = {  # noqa: RUF012
        "rp_session": "RP Session",
        "cutscene": "Cutscene",
        "lore": "Lore",
        "thread_bonus": "Plot Bonus",
        "rp_channel_session": "RP Channel Session",
    }

    TYPE_DEFAULT_MULTIPLIERS = {  # noqa: RUF012
        ArcType.STORY: {s: Decimal("1.0") for s in XP_SOURCES},
        ArcType.DOWNTIME: {s: Decimal("0.0") for s in XP_SOURCES},
    }

    def get_xp_multiplier(self, source: str) -> Decimal:
        """Return the active XP multiplier for *source*: per-arc override or type default.

        Args:
            source: One of XP_SOURCES.

        Returns:
            Decimal multiplier (1.0 = full, 0.0 = paused, 2.0 = doubled).

        Raises:
            ValueError: if *source* is not in XP_SOURCES.
        """
        if source not in self.XP_SOURCES:
            raise ValueError(f"Unknown XP source {source!r}. Valid: {', '.join(self.XP_SOURCES)}")
        override = getattr(self, f"xp_mult_{source}")
        if override is not None:
            return override
        return self.TYPE_DEFAULT_MULTIPLIERS[self.arc_type][source]

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    def create_arc(cls, name, creator, description="", arc_type=None, ends_on=None):
        """Create a new PlotArc with an auto-assigned arc_number.

        Args:
            name: Arc name.
            creator: ObjectDB character instance (staff).
            description: Brief tagline (optional).
            arc_type: One of ArcType choices; defaults to STORY.
            ends_on: Planned end date (optional).

        Returns:
            The newly created PlotArc instance.
        """
        if arc_type is None:
            arc_type = cls.ArcType.STORY
        current_max = cls.objects.aggregate(max_num=Max("arc_number")).get("max_num") or 0
        arc = cls.objects.create(
            arc_number=current_max + 1,
            name=name,
            description=description,
            arc_type=arc_type,
            ends_on=ends_on,
            creator=creator,
            creator_name=creator.key if creator else "Unknown",
        )
        return arc

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def save(self, **kwargs):
        """Save the arc and record any change to which arc is current, or to its type.

        A queryset ``update()`` of ``is_current`` or ``arc_type`` bypasses this
        and leaves ``ArcCurrencyPeriod`` wrong, so change those through ``save()``.
        """
        fields = kwargs.get("update_fields")
        if fields is not None:
            fields = kwargs["update_fields"] = frozenset(fields)
            if not fields & {"is_current", "arc_type"}:
                super().save(**kwargs)
                return
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        kwargs["using"] = using
        with transaction.atomic(using=using):
            super().save(**kwargs)
            ArcCurrencyPeriod.sync(using)

    @classmethod
    def lock_current_story(cls, using):
        """Lock and return the current arc if it's an active story arc, else None.

        Call it inside the plot writer. It looks twice: if another arc was made
        current while this waited for the lock, PostgreSQL returns no row rather
        than the new one. Rolling back the savepoint gives up the first lock, so
        only one arc is ever held.
        """
        arcs = cls.objects.using(using).filter(
            is_current=True, status=cls.Status.ACTIVE, arc_type=cls.ArcType.STORY
        )
        for _ in range(2):
            sid = transaction.savepoint(using=using)
            arc = arcs.select_for_update().first()
            if arc is not None:
                transaction.savepoint_commit(sid, using=using)
                return arc
            transaction.savepoint_rollback(sid, using=using)
        return None

    def plots_to_end(self):
        """Return the plots that concluding this arc would end; none with the setting off."""
        if not _setting_on("PLOTS_ARC_END_CONCLUDES_PLOTS"):
            return ArcPlots()
        using = self._state.db or router.db_for_read(PlotThread)
        status = PlotThread.Status
        plots = list(
            PlotThread.objects.using(using)
            .filter(arc_id=self.pk, status__in=(status.ACTIVE, status.PROPOSED))
            .order_by("plot_number")
        )
        concluding = tuple(plot for plot in plots if plot.status == status.ACTIVE)
        return ArcPlots(
            concluding=concluding,
            archiving=tuple(plot for plot in plots if plot.status == status.PROPOSED),
            no_bonus=bool(concluding) and self.get_xp_multiplier("thread_bonus") == 0,
        )

    def _mark_concluded(self):
        """Save the arc as concluded and not current. Returns whether it was current."""
        update_fields = ["status", "concluded_at"]
        self.status = self.Status.CONCLUDED
        self.concluded_at = timezone.now()
        was_current = self.is_current
        if was_current:
            self.is_current = False
            update_fields.append("is_current")
        self.save(update_fields=update_fields)
        return was_current

    def conclude(self, concluded_by=None, *, confirmed=None):
        """Conclude the arc and, with PLOTS_ARC_END_CONCLUDES_PLOTS on, end its plots.

        Active plots conclude and proposed ones are archived. Each ends in its own
        transaction after the arc's own, so call this outside a transaction. A plot
        that fails is logged and listed, and the rest carry on. A plot that turns from
        proposed to active before its turn, or back, is listed and left alone.

        Args:
            concluded_by: The staff character, recorded on each plot.
            confirmed: The ArcPlots staff agreed to, from plots_to_end().

        Returns:
            ArcOutcome, whose ``concluded`` lists the plots this call concluded.

        Raises:
            ArcPlotsChanged: if the plots differ from *confirmed*. Nothing changes.
            ValueError: if the setting is on and the arc is already concluded.
        """
        if not _setting_on("PLOTS_ARC_END_CONCLUDES_PLOTS"):
            if self._mark_concluded():
                plot_signals.arc_currency_changed.send(
                    sender=type(self), arc=self, became_current=False
                )
            return ArcOutcome([], [], [], [])

        using = router.db_for_write(type(self), instance=self)

        def write():
            arcs = PlotArc.objects.using(using)
            if connections[using].vendor == "sqlite":
                arcs.filter(pk=self.pk).update(status=F("status"))
            arc = arcs.select_for_update().get(pk=self.pk)
            if arc.status == self.Status.CONCLUDED:
                raise ValueError(f"Arc #{arc.arc_number} is already concluded.")
            # Listed after the lock, so a plot that joined while this waited is included.
            plots = arc.plots_to_end()
            if confirmed is not None and plots != confirmed:
                raise ArcPlotsChanged(plots)
            return arc, plots, arc._mark_concluded()

        arc, plots, was_current = _as_writer(using, write)
        self.status, self.concluded_at = arc.status, arc.concluded_at
        self.is_current = arc.is_current
        if was_current:
            # Robust, because a receiver that raises would leave every plot unended.
            plot_signals.arc_currency_changed.send_robust(
                sender=type(self), arc=self, became_current=False
            )
        outcome = ArcOutcome([], [], [], [])
        for plot in (*plots.concluding, *plots.archiving):
            try:
                ended = plot._end_with_arc(arc, concluded_by)
            except Exception:
                logger.exception(
                    "Plot #%s could not be ended with arc #%s", plot.plot_number, arc.arc_number
                )
                outcome.failed.append(plot)
                continue
            if ended is None:
                continue
            if ended.status == PlotThread.Status.CONCLUDED:
                outcome.concluded.append(ended)
            elif ended.status == PlotThread.Status.ARCHIVED:
                outcome.archived.append(ended)
            else:
                outcome.changed.append(ended)
        return outcome

    def archive(self):
        """Transition to ARCHIVED."""
        self.status = self.Status.ARCHIVED
        self.save(update_fields=["status"])


class ArcCurrencyPeriod(models.Model):
    """One stretch of time during which an arc was the current arc.

    Rows are written by ``sync()``, which ``PlotArc.save()`` and arc deletion
    call. ``arc_type`` is a copy, so changing an arc's type later doesn't
    rewrite the past, and deleting an arc keeps its history. Quiet plots use
    the downtime periods: that time doesn't count towards going quiet.
    """

    arc = models.ForeignKey(
        PlotArc,
        on_delete=models.SET_NULL,
        null=True,
        related_name="currency_periods",
    )
    arc_type = models.CharField(max_length=12, choices=PlotArc.ArcType.choices)
    started_at = models.DateTimeField(db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]  # noqa: RUF012
        constraints = [  # noqa: RUF012
            # An index on ended_at itself would allow several open rows, because
            # unique indexes treat NULLs as distinct.
            models.UniqueConstraint(
                models.ExpressionWrapper(
                    Q(ended_at__isnull=True), output_field=models.BooleanField()
                ),
                condition=Q(ended_at__isnull=True),
                name="evennia_plots_arccurrencyperiod_one_open",
            )
        ]

    def __str__(self):
        end = self.ended_at.date() if self.ended_at else "now"
        return f"{self.get_arc_type_display()} arc current {self.started_at.date()} to {end}"

    @classmethod
    def sync(cls, using):
        """Make the open period match the arc that is current now."""
        with transaction.atomic(using=using):
            open_periods = cls.objects.using(using).filter(ended_at__isnull=True)
            # Lock first, then read again: another writer may have closed the
            # row, or changed the current arc, while this one waited.
            list(open_periods.select_for_update().values_list("pk", flat=True))
            current = (
                PlotArc.objects.using(using)
                .filter(is_current=True)
                .values_list("pk", "arc_type")
                .first()
            )
            period = open_periods.first()
            if period is not None and (period.arc_id, period.arc_type) == current:
                return
            now = timezone.now()
            if period is not None:
                period.ended_at = now
                period.save(using=using, update_fields=["ended_at"])
            if current is not None:
                cls.objects.using(using).create(
                    arc_id=current[0], arc_type=current[1], started_at=now
                )


@receiver(post_delete, sender=PlotArc, dispatch_uid="evennia_plots.close_arc_period")
def _close_deleted_arc_period(sender, using, **kwargs):
    ArcCurrencyPeriod.sync(using)


# ---------------------------------------------------------------------------
# PlotThread
# ---------------------------------------------------------------------------


class PlotThread(models.Model):
    """A plot: a named narrative container linking Scenes, Posts, CalendarEvents, and Lore.

    Players call this a *plot*; the class keeps its older name until 1.0.

    Status lifecycle::

        proposed → active → concluded  (intentional wrap-up; bonus XP awarded)
                          → archived   (stale; no bonus)

    Concluding or archiving turns open threads into loose ends and declines
    pending thread requests.

    Privacy modes:

    - PUBLIC      — anyone can view and link content
    - PRIVATE     — only owners (and staff) can view and link
    - INVITE_ONLY — anyone can view; only owners and invited characters can link

    Contribution policy (who may add threads and edit Story so far):

    - OWNERS  — owners and staff only
    - REQUEST — anyone who can link may request a thread; owners accept or
      decline. Owners and staff edit the story.
    - OPEN    — anyone who can link adds threads directly, and anyone who may
      post updates edits the story

    Bonus XP (computed at conclusion, max 5):

    - +3  Any linked CalendarEvent had advance_notice_met=True when linked.
    - +1  At least two linked scenes.
    - +1  At least one PlotBoardLink with is_ic_post=True.

    bonus_xp_computed is stored on conclusion; bonus_xp_awarded flips to True
    after the XP batch distributes the bonus to PlotParticipants.
    """

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        ACTIVE = "active", "Active"
        CONCLUDED = "concluded", "Concluded"
        ARCHIVED = "archived", "Archived"

    class Privacy(models.TextChoices):
        PUBLIC = "public", "Public"
        PRIVATE = "private", "Private"
        INVITE_ONLY = "invite_only", "Invite-Only"

    class ContributionPolicy(models.TextChoices):
        OWNERS = "owners", "Owners only"
        REQUEST = "request", "By request"
        OPEN = "open", "Open"

    plot_number = models.PositiveIntegerField(
        unique=True,
        help_text="Auto-incremented globally. Used as the human-readable plot ID.",
    )
    name = models.CharField(max_length=255, db_index=True)
    description = models.CharField(
        max_length=500,
        blank=True,
        help_text="Brief tagline. Evolving narrative detail lives in PlotUpdate blocks.",
    )
    tags = models.ManyToManyField(PlotTag, blank=True, related_name="threads")
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PROPOSED,
        db_index=True,
    )
    privacy = models.CharField(
        max_length=12,
        choices=Privacy.choices,
        default=Privacy.PUBLIC,
        db_index=True,
    )
    creator = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The character who started the plot. Who runs it is PlotOwner.",
    )
    creator_name = models.CharField(max_length=255, blank=True)
    arc = models.ForeignKey(
        PlotArc,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="threads",
        help_text="Optional parent arc (staff-assigned).",
    )
    invited_characters = models.ManyToManyField(
        "objects.ObjectDB",
        blank=True,
        related_name="evennia_plots_invites",
        help_text="Characters explicitly invited to link content (invite_only plots).",
    )
    contribution_policy = models.CharField(
        max_length=8,
        choices=ContributionPolicy.choices,
        default=ContributionPolicy.OPEN,
        help_text="Who, besides owners and staff, may add threads and edit Story so far.",
    )
    story_so_far = models.TextField(
        blank=True,
        default="",
        help_text="What has happened so far, at most 2,000 characters. "
        "Written only by evennia_plots.story.",
    )
    # Anti-favoritism audit log. JSON list of {staff, target, at} entries.
    hook_log = models.JSONField(
        default=list,
        blank=True,
        help_text="Staff-visible record of +hook calls targeting this plot.",
    )
    # Staff stepping in for owners. JSON list of {staff, action, detail, at}.
    staff_log = models.JSONField(
        default=list,
        blank=True,
        help_text="Record of staff actions on this plot's owners and threads. Never trimmed.",
    )
    bonus_xp_computed = models.SmallIntegerField(
        default=0,
        help_text="Computed at conclusion (0–5). Distributed by the XP batch.",  # noqa: RUF001
    )
    bonus_xp_awarded = models.BooleanField(
        default=False,
        help_text="Flipped to True after the XP batch distributes the bonus.",
    )
    bonus_xp_flag_reason = models.CharField(
        max_length=500,
        blank=True,
        help_text="Set by anti-gaming sweep when thread was concluded too quickly.",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    last_activity_at = models.DateTimeField(
        default=timezone.now,
        db_index=True,
        editable=False,
        help_text="When the plot last moved. Set by record_activity().",
    )
    concluded_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]  # noqa: RUF012
        verbose_name = "plot"
        verbose_name_plural = "plots"

    def __str__(self):
        return f"#{self.plot_number} {self.name}"

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    def create_thread(
        cls, name, creator, description="", privacy="public", contribution_policy=None
    ):
        """Create a new plot with an auto-assigned plot_number.

        The creator becomes its first owner.

        Args:
            name: Plot name.
            creator: ObjectDB character instance.
            description: Brief tagline (optional).
            privacy: One of "public", "private", "invite_only".
            contribution_policy: One of "owners", "request", "open"; defaults to open.

        Returns:
            The newly created PlotThread instance.
        """
        from django.db import router

        from evennia_links.topics import producer_unit

        using = router.db_for_write(cls)
        with producer_unit(using):
            current_max = (
                cls.objects.using(using).aggregate(max_num=Max("plot_number")).get("max_num") or 0
            )
            thread = cls.objects.using(using).create(
                plot_number=current_max + 1,
                name=name,
                description=description,
                privacy=privacy,
                contribution_policy=contribution_policy or cls.ContributionPolicy.OPEN,
                creator=creator,
                creator_name=creator.key if creator else "Unknown",
            )
            if creator is not None:
                PlotOwner.objects.create(
                    plot=thread,
                    character=creator,
                    character_name=creator.key,
                    added_by=creator,
                    added_by_name=creator.key,
                )
            plot_signals.plot_thread_created.send(sender=cls, thread=thread)
            return thread

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def record_activity(self, at=None):
        """Move ``last_activity_at`` forward, never back.

        Call it inside the plot writer, so a failed write takes its timestamp
        with it. Follows, interest, mutes and views are not activity.
        """
        at = at or timezone.now()
        using = router.db_for_write(type(self), instance=self)
        type(self).objects.using(using).filter(pk=self.pk, last_activity_at__lt=at).update(
            last_activity_at=at
        )
        self.last_activity_at = max(self.last_activity_at, at)

    def activate(self, *, require_proposed=False):
        """Transition from PROPOSED to ACTIVE.

        With PLOTS_JOIN_CURRENT_ARC on, a plot with no arc joins the current story arc.

        Args:
            require_proposed: Raise ValueError if the plot is no longer proposed.
        """
        using = router.db_for_write(type(self), instance=self)

        def write(plot):
            if require_proposed and plot.status != self.Status.PROPOSED:
                raise ValueError(f"Plot is already {plot.get_status_display()}.")
            activated = plot.status != self.Status.ACTIVE
            self.status = plot.status = self.Status.ACTIVE
            fields = ["status"]
            if _setting_on("PLOTS_JOIN_CURRENT_ARC"):
                # Decide from the locked row: staff may have linked an arc since self was read.
                if activated and plot.arc_id is None:
                    arc = PlotArc.lock_current_story(using)
                    if arc is not None:
                        plot.arc = arc
                        fields.append("arc")
                self.arc = plot.arc
            self.save(update_fields=fields)
            if activated:
                plot.record_activity()
            self.last_activity_at = plot.last_activity_at
            plot_signals.plot_thread_activated.send(sender=type(self), thread=self)

        try:
            with_topic_plot_writer(self, write)
        except Exception:
            self.refresh_from_db()
            raise

    def conclude(self, concluded_by=None, *, authorize=None):
        """Conclude the plot or return its XP award if already concluded."""
        bonus, _ = self._conclude(concluded_by, authorize, allow_repeat=True)
        return bonus

    def conclude_with_checklist(self, concluded_by=None, *, authorize=None):
        """Transition the plot and return the committed XP award and its criteria."""
        return self._conclude(concluded_by, authorize)

    def _conclude(self, concluded_by, authorize, *, allow_repeat=False):
        def write(plot):
            if authorize is not None and not authorize(plot):
                raise PermissionDenied("Only the plot's owners (or staff) can conclude it.")
            if allow_repeat and plot.status == self.Status.CONCLUDED:
                self.status = plot.status
                self.concluded_at = plot.concluded_at
                self.bonus_xp_computed = plot.bonus_xp_computed
                return plot.bonus_xp_computed, []
            return self._conclude_locked(plot, concluded_by)

        try:
            return with_topic_plot_writer(self, write)
        except Exception:
            self.refresh_from_db()
            raise

    def _conclude_locked(self, plot, concluded_by):
        from evennia_plots.activity import Kind, occurrence, stage

        if plot.status not in (self.Status.ACTIVE, self.Status.PROPOSED):
            raise ValueError(f"Plot #{plot.plot_number} is already {plot.get_status_display()}.")
        checklist = plot._bonus_xp_checklist()
        bonus = sum(points for points, _ in checklist)
        self.bonus_xp_computed = plot.bonus_xp_computed = bonus
        self.status = plot.status = self.Status.CONCLUDED
        self.concluded_at = plot.concluded_at = timezone.now()
        self.save(update_fields=["status", "concluded_at", "bonus_xp_computed"])
        _, closed = plot._close_story_threads_locked(concluded_by)
        stage(occurrence(Kind.CONCLUDED, plot, concluded_by), *closed)
        plot_signals.plot_thread_concluded.send(
            sender=type(self), thread=self, bonus_xp=bonus, concluded_by=concluded_by
        )
        return bonus, checklist

    def archive(self, archived_by=None, *, authorize=None):
        """Transition to ARCHIVED (no bonus)."""

        def write(plot):
            if authorize is not None and not authorize(plot):
                raise PermissionDenied("Only staff can archive plots.")
            self._archive_locked(plot, archived_by)

        try:
            with_topic_plot_writer(self, write)
        except Exception:
            self.refresh_from_db()
            raise

    def _archive_locked(self, plot, actor):
        from evennia_plots.activity import Kind, occurrence, stage

        if plot.status == self.Status.ARCHIVED:
            raise ValueError(f"Plot #{plot.plot_number} is already archived.")
        self.status = plot.status = self.Status.ARCHIVED
        self.archived_at = plot.archived_at = timezone.now()
        self.save(update_fields=["status", "archived_at"])
        _, closed = plot._close_story_threads_locked(actor)
        stage(occurrence(Kind.ARCHIVED, plot, actor), *closed)
        plot_signals.plot_thread_archived.send(sender=type(self), thread=self)

    def _end_with_arc(self, arc, actor):
        """Conclude or archive this plot, as its status here calls for, because *arc* concluded.

        Returns the plot as saved, or None if it had already ended or left the arc.
        If its saved status now calls for the other ending, which staff didn't agree
        to, the plot is returned as it is.
        """
        done, changed = [], []

        def write(plot):
            changed.clear()
            if done:
                # The writer runs this again after a "locked" error. If the first pass was
                # saved, a commit callback raised it. If not, start over.
                if done[-1].staff_log[-1] in plot.staff_log:
                    logger.warning(
                        "Plot #%s ended with arc #%s, but a follow-up hit a locked database",
                        plot.plot_number,
                        arc.arc_number,
                    )
                    return
                done.clear()
            if plot.arc_id != arc.pk:
                return
            if plot.status == self.Status.ACTIVE:
                verb, end = "concluded", plot._conclude_locked
            elif plot.status == self.Status.PROPOSED:
                verb, end = "archived", plot._archive_locked
            else:
                return
            if plot.status != self.status:
                changed.append(plot)
                return
            # Log first: a receiver that adds its own entry would otherwise be overwritten.
            plot.log_staff_action(actor, f"{verb} with arc #{arc.arc_number}")
            end(plot, actor)
            done.append(plot)

        try:
            with_topic_plot_writer(self, write)
        except Exception:
            # An on_commit callback can raise after the plot is saved.
            using = router.db_for_write(type(self), instance=self)
            saved = type(self).objects.using(using).filter(pk=self.pk)
            if not done or not saved.filter(status=done[-1].status).exists():
                raise
            logger.exception(
                "Plot #%s ended with arc #%s, but a follow-up failed",
                self.plot_number,
                arc.arc_number,
            )
        return next(iter(done or changed), None)

    def close_story_threads(self):
        """Close open and requested threads, returning their respective counts."""
        from evennia_plots.activity import stage

        def write(plot):
            counts, closed = plot._close_story_threads_locked()
            stage(*closed)
            return counts

        return with_plot_writer(self.pk, write)

    def _close_story_threads_locked(self, actor=None):
        from evennia_plots.activity import Kind, enabled, occurrence

        now = timezone.now()
        open_threads = self.story_threads.filter(status=StoryThread.Status.OPEN)
        threads = list(open_threads) if enabled() else []
        loose = open_threads.update(status=StoryThread.Status.LOOSE_END, updated_at=now)
        declined = self.story_threads.filter(status=StoryThread.Status.REQUESTED).update(
            status=StoryThread.Status.DECLINED,
            decline_reason="The plot ended before this request was answered.",
            decided_by=None,
            decided_by_name="",
            updated_at=now,
        )
        for thread in threads:
            thread.plot = self
            thread.status = StoryThread.Status.LOOSE_END
        return (loose, declined), [occurrence(Kind.CLOSED, self, actor, thread=t) for t in threads]

    # ------------------------------------------------------------------
    # Bonus XP
    # ------------------------------------------------------------------

    def _compute_bonus_xp(self):
        """Return the sum of qualifying XP criteria."""
        return sum(points for points, _ in self._bonus_xp_checklist())

    def _bonus_xp_checklist(self):
        """Return the three possible XP criteria that qualified.

        Checklist:

        - +3  Any linked CalendarEvent had advance_notice_met=True.
        - +1  Thread has 2 or more linked scenes.
        - +1  Thread has at least one PlotBoardLink with is_ic_post=True.

        """
        checklist = []
        scopes = self.story_threads.exclude(status__in=("requested", "declined"))
        if (
            self.calendar_links.filter(advance_notice_met=True).exists()
            or StoryCalendarLink.objects.filter(
                story_thread__in=scopes, advance_notice_met=True
            ).exists()
        ):
            checklist.append((3, "calendar event with 1+ week advance notice"))
        scene_ids = self.scene_links.values_list("scene_id", flat=True).order_by()
        scoped_scene_ids = (
            StorySceneLink.objects.filter(story_thread__in=scopes)
            .values_list("scene_id", flat=True)
            .order_by()
        )
        if len(list(scene_ids.union(scoped_scene_ids)[:2])) >= 2:
            checklist.append((1, "multiple linked scenes"))
        from evennia_links.collect import collect_dicts

        content = collect_dicts(plot_signals.collect_thread_content, sender=type(self), thread=self)
        if (
            self.board_links.filter(is_ic_post=True).exists()
            or StoryBoardLink.objects.filter(story_thread__in=scopes, is_ic_post=True).exists()
        ):
            checklist.append((1, "linked cutscene post"))
        elif any(value is True for value in content.values()):
            checklist.append((1, "linked creative contribution"))
        return checklist

    @property
    def bonus_xp_should_award(self):
        """True when there is bonus XP to give and the arc's thread_bonus mult > 0."""
        if self.bonus_xp_computed <= 0:
            return False
        from evennia_plots.integrations.gating import resolve_xp_multiplier

        return resolve_xp_multiplier("thread_bonus", thread=self) > 0

    # ------------------------------------------------------------------
    # Permissions
    # ------------------------------------------------------------------

    def owner_ids(self):
        """Return the set of ObjectDB pks of this plot's owners."""
        return set(
            self.owners.filter(character__isnull=False).values_list("character_id", flat=True)
        )

    def is_owner(self, character):
        """Return True if *character* is one of this plot's owners."""
        if character is None:
            return False
        return self.owners.filter(character_id=character.pk).exists()

    def can_manage(self, character):
        """Return True if *character* may manage this plot: an owner, or staff."""
        if character is None:
            return False
        return is_plot_staff(character) or self.is_owner(character)

    @property
    def is_owner_led(self):
        """True while the plot has an open held thread: its owners are steering it."""
        return self.story_threads.filter(status=StoryThread.Status.OPEN, is_held=True).exists()

    def log_staff_action(self, staff, action, detail=""):
        """Append a staff action to staff_log. The log is never trimmed."""
        log = list(self.staff_log or [])
        log.append(
            {
                "staff": staff.key if staff else "System",
                "action": action,
                "detail": detail,
                "at": timezone.now().isoformat(),
            }
        )
        self.staff_log = log
        self.save(update_fields=["staff_log"])

    def can_link(self, character):
        """Return True if *character* may link content to this plot.

        Rules:

        - Plot must be ACTIVE.
        - PUBLIC: anyone may link.
        - PRIVATE: only owners and staff.
        - INVITE_ONLY: owners, invited characters, and staff.
        """
        if self.status != self.Status.ACTIVE:
            return False
        if is_plot_staff(character):
            return True
        if self.is_owner(character):
            return True
        if self.privacy == self.Privacy.PUBLIC:
            return True
        if self.privacy == self.Privacy.INVITE_ONLY:
            return self.invited_characters.filter(pk=character.pk).exists()
        return False

    def can_view(self, character):
        """Return True if *character* may view this plot.

        PUBLIC and INVITE_ONLY plots are visible to all.
        PRIVATE plots are visible only to owners and staff.
        """
        if self.privacy != self.Privacy.PRIVATE:
            return True
        if character is None:
            return False
        if is_plot_staff(character):
            return True
        return self.is_owner(character)

    def is_participant(self, character):
        """Return True if *character* is a participant, an owner, or invited.

        This governs OOC visibility and posting updates. XP never reads it:
        the conclusion bonus goes to PlotParticipant rows only.
        """
        if character is None:
            return False
        if self.is_owner(character):
            return True
        if self.invited_characters.filter(pk=character.pk).exists():
            return True
        return self.participants.filter(character=character, is_active=True).exists()

    def can_update(self, character):
        """Return True if *character* may append PlotUpdate blocks."""
        if self.status != self.Status.ACTIVE:
            return False
        return self.is_participant(character) or is_plot_staff(character)

    def edit(
        self,
        editor,
        name=None,
        description=None,
        privacy=None,
        contribution_policy=None,
        *,
        authorize=None,
    ):
        """Update editable fields and fire plot_thread_edited.

        Args:
            editor: ObjectDB character making the edit.
            name: New name, or None to leave unchanged.
            description: New description, or None to leave unchanged.
            privacy: New privacy value, or None to leave unchanged.
            contribution_policy: New contribution policy, or None to leave unchanged.
        """
        from evennia_plots.follows import reconcile, reconcile_mutes

        changes = {
            field: value
            for field, value in {
                "name": name,
                "description": description,
                "privacy": privacy,
                "contribution_policy": contribution_policy,
            }.items()
            if value is not None
        }

        def write(current):
            if authorize is not None:
                authorize(current)
            old_privacy = current.privacy
            if "privacy" in changes:
                reconcile_mutes(current, using=current._state.db)
            for field, value in changes.items():
                setattr(current, field, value)
            if changes:
                current.save(update_fields=list(changes))
            if old_privacy != current.privacy:
                reconcile(current, using=current._state.db)
            for field in changes:
                setattr(self, field, getattr(current, field))
            plot_signals.plot_thread_edited.send(sender=type(self), thread=self, editor=editor)

        if "privacy" in changes:
            with_topic_plot_writer(self, write)
        else:
            with_plot_writer(self.pk, write)


# ---------------------------------------------------------------------------
# PlotParticipant
# ---------------------------------------------------------------------------


class PlotParticipant(models.Model):
    """Tracks who has participated in a PlotThread.

    Auto-created (get_or_create) by the scene_linked_to_thread signal listener
    when a Scene is linked: each seated (participant-role) active
    SceneParticipant of the linked scene becomes a PlotParticipant; observers
    don't. Players can also become participants by posting a
    PlotUpdate.

    Uniqueness: one record per (thread, character) pair.
    """

    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="participants",
    )
    character = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    character_name = models.CharField(max_length=255, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [("thread", "character")]  # noqa: RUF012
        ordering = ["joined_at"]  # noqa: RUF012

    def __str__(self):
        return f"{self.character_name} → {self.thread}"


# ---------------------------------------------------------------------------
# PlotOwner
# ---------------------------------------------------------------------------


class PlotOwner(models.Model):
    """A character who runs a plot.

    Owners manage the plot: its tagline, privacy, invitations,
    contribution policy and threads. The creator is the first owner. Ownership is deliberately
    separate from PlotParticipant, which decides who receives the conclusion
    bonus, so adding an owner never hands out XP.
    """

    plot = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="owners",
    )
    character = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    character_name = models.CharField(max_length=255, blank=True)
    added_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    added_by_name = models.CharField(max_length=255, blank=True)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("plot", "character")]  # noqa: RUF012
        ordering = ["added_at", "pk"]  # noqa: RUF012

    def __str__(self):
        return f"{self.character_name} owns {self.plot}"


# ---------------------------------------------------------------------------
# StoryThread
# ---------------------------------------------------------------------------


class StoryThread(models.Model):
    """A thread: an open question, problem or lead inside one plot.

    Players call this a *thread*. The class is not named ``PlotThread`` because
    that name still means the plot (see the module docstring).

    Status lifecycle::

        requested → open | declined | (withdrawn: deleted)
        open      → resolved | dropped | loose_end (plot concluded or archived)
        resolved / dropped → open (reopened)
        loose_end → carried (into a sequel plot)

    A *held* thread is one whose answer the plot's owners already know. Owners
    may write that answer down as a sealed answer, readable by owners and staff
    only until someone who manages the plot reveals it. Earlier wordings are
    kept in StoryThreadAnswerVersion, so a revealed answer shows its history.

    Threads have no effect on XP.
    """

    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Resolved"
        DROPPED = "dropped", "Dropped"
        DECLINED = "declined", "Declined"
        LOOSE_END = "loose_end", "Loose end"
        CARRIED = "carried", "Carried forward"

    plot = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="story_threads",
    )
    number = models.PositiveSmallIntegerField(
        help_text="Sequential within the plot and never reused. Shown as #<plot>.<number>.",
    )
    title = models.CharField(max_length=200)
    detail = models.CharField(
        max_length=500,
        blank=True,
        help_text="Optional OOC context for the thread.",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    is_held = models.BooleanField(
        default=False,
        help_text="The plot's owners already know the answer.",
    )
    sealed_answer = models.TextField(
        blank=True,
        help_text="The owners' intended answer. Owners and staff only until revealed.",
    )
    sealed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an answer was first sealed. Later edits are versioned.",
    )
    sealed_answer_revealed = models.BooleanField(default=False)
    resolution = models.CharField(
        max_length=1000,
        blank=True,
        help_text="OOC summary of how the thread resolved.",
    )
    created_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by_name = models.CharField(max_length=255, blank=True)
    decided_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Who accepted or declined the request.",
    )
    decided_by_name = models.CharField(max_length=255, blank=True)
    decline_reason = models.CharField(max_length=500, blank=True)
    resolved_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    resolved_by_name = models.CharField(max_length=255, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    carried_to = models.OneToOneField(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="carried_from",
        help_text="The thread this loose end became in a sequel plot.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["plot", "number"]  # noqa: RUF012
        verbose_name = "thread"
        verbose_name_plural = "threads"
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=["plot", "number"], name="evennia_plots_storythread_unique_number"
            ),
            models.CheckConstraint(
                condition=Q(is_held=True) | Q(sealed_answer=""),
                name="evennia_plots_storythread_sealed_needs_held",
            ),
        ]

    def __str__(self):
        return f"{self.ref} {self.title}"

    @property
    def ref(self):
        """The thread's public reference, e.g. ``#12.3``."""
        return f"#{self.plot.plot_number}.{self.number}"

    @property
    def has_sealed_answer(self):
        return bool(self.sealed_answer.strip())

    @property
    def answer_is_sealed(self):
        """True while a sealed answer exists and has not been revealed."""
        return self.has_sealed_answer and not self.sealed_answer_revealed

    @classmethod
    def next_number(cls, plot):
        current_max = cls.objects.filter(plot=plot).aggregate(m=Max("number")).get("m") or 0
        return current_max + 1


class StoryThreadAnswerVersion(AbstractVersion):
    """An earlier wording of a thread's sealed answer.

    Stores the OLD answer before each edit, so "decided in advance" can be
    checked. Readable by owners and staff, and by everyone once revealed.
    """

    parent = models.ForeignKey(
        StoryThread,
        on_delete=models.CASCADE,
        related_name="answer_versions",
    )

    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]  # noqa: RUF012


class StoryThreadInterest(models.Model):
    """A character's interest in a thread; ``is_lead`` means "I'm chasing this".

    A social signal only: leads have no permissions beyond resolving an
    unheld thread, and any number of characters may lead.
    """

    thread = models.ForeignKey(
        StoryThread,
        on_delete=models.CASCADE,
        related_name="interests",
    )
    character = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.CASCADE,
        related_name="+",
    )
    character_name = models.CharField(max_length=255, blank=True)
    is_lead = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("thread", "character")]  # noqa: RUF012
        ordering = ["-is_lead", "created_at", "pk"]  # noqa: RUF012

    def __str__(self):
        role = "leads" if self.is_lead else "follows"
        return f"{self.character_name} {role} {self.thread}"


# ---------------------------------------------------------------------------
# PlotUpdate
# ---------------------------------------------------------------------------


class PlotUpdate(models.Model):
    """An append-only narrative journal block for a PlotThread or PlotArc.

    IC blocks are visible to all viewers who can see the thread.
    OOC blocks are restricted to participants, invited characters, and staff.

    block_number is sequential per thread (or per arc) and is used in edit
    commands. Editing sets edited_at; no full version history by default —
    the sequence of blocks IS the history. PlotUpdateVersion can be layered on
    for richer edit-history.
    """

    class UpdateType(models.TextChoices):
        IC = "ic", "IC"
        OOC = "ooc", "OOC"

    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="updates",
    )
    arc = models.ForeignKey(
        PlotArc,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="updates",
    )
    update_type = models.CharField(
        max_length=3,
        choices=UpdateType.choices,
        default=UpdateType.IC,
    )
    content = models.TextField()
    author = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    author_name = models.CharField(max_length=255, blank=True)
    block_number = models.PositiveSmallIntegerField(
        help_text="Sequential per thread or arc. Used in edit commands.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]  # noqa: RUF012

    def __str__(self):
        parent = f"Thread #{self.thread_id}" if self.thread_id else f"Arc #{self.arc_id}"
        return f"{parent} Block {self.block_number} [{self.update_type}]"

    def clean(self):
        from django.core.exceptions import ValidationError

        if bool(self.thread_id) == bool(self.arc_id):
            raise ValidationError("Exactly one of 'thread' or 'arc' must be set on a PlotUpdate.")

    @classmethod
    def create_update(cls, parent, author, content, update_type="ic"):
        """Append a new PlotUpdate block, auto-assigning block_number.

        Args:
            parent: A PlotThread or PlotArc instance.
            author: ObjectDB character instance.
            content: The update text.
            update_type: "ic" or "ooc".

        Returns:
            The newly created PlotUpdate instance.
        """
        if isinstance(parent, PlotThread):
            from evennia_plots.activity import Kind, occurrence, stage

            def write(plot):
                if not plot.can_view(author) or not plot.can_update(author):
                    if plot.status != plot.Status.ACTIVE:
                        raise PermissionDenied(
                            f"Plot #{plot.plot_number} is {plot.get_status_display()} and not accepting updates."
                        )
                    raise PermissionDenied("You must be a participant or an owner to post updates.")
                current_max = (
                    cls.objects.filter(thread=plot).aggregate(m=Max("block_number"))["m"] or 0
                )
                update = cls.objects.create(
                    thread=plot,
                    update_type=update_type,
                    content=content,
                    author=author,
                    author_name=author.key,
                    block_number=current_max + 1,
                )
                plot.record_activity()
                kind = Kind.OOC if update_type == cls.UpdateType.OOC else Kind.IC
                stage(occurrence(kind, plot, author, subject_id=update.pk))
                plot_signals.plot_update_created.send(sender=cls, update=update)
                return update

            return with_plot_writer(parent.pk, write)

        current_max = cls.objects.filter(arc=parent).aggregate(m=Max("block_number"))["m"] or 0
        update = cls.objects.create(
            arc=parent,
            update_type=update_type,
            content=content,
            author=author,
            author_name=author.key if author else "Unknown",
            block_number=current_max + 1,
        )
        plot_signals.plot_update_created.send(sender=cls, update=update)
        return update

    def edit(self, content, *, update_type=None, snapshot_editor=None):
        """Replace this block's text, and optionally its type.

        Line endings and surrounding space don't count as a change: browsers
        send CRLF where the in-game editor stores LF.

        Args:
            content: The new text.
            update_type: "ic" or "ooc"; ``None`` keeps the current type.
            snapshot_editor: When given, the old text is kept as a
                PlotUpdateVersion credited to this character.

        Returns:
            bool: False if nothing changed, in which case nothing is written.
        """
        content = normalize_newlines(content)

        def write(plot=None):
            current = type(self).objects.select_for_update().get(pk=self.pk)
            new_type = update_type or current.update_type
            old_content = normalize_newlines(current.content)
            changed = content.strip() != old_content.strip() or new_type != current.update_type
            if changed:
                if snapshot_editor is not None:
                    PlotUpdateVersion.create_version(
                        parent=current, content=current.content, editor=snapshot_editor
                    )
                current.content = content
                current.update_type = new_type
                current.edited_at = timezone.now()
                current.save(update_fields=["content", "update_type", "edited_at"])
                if plot is not None:
                    plot.record_activity()
            self.content = current.content
            self.update_type = current.update_type
            self.edited_at = current.edited_at
            return changed

        if self.thread_id is not None:
            return with_plot_writer(self.thread_id, write)
        with transaction.atomic(using=router.db_for_write(type(self), instance=self)):
            return write()


# ---------------------------------------------------------------------------
# PlotUpdateVersion
# ---------------------------------------------------------------------------


class PlotUpdateVersion(AbstractVersion):
    """Version snapshot for a PlotUpdate block.

    Stores the OLD content before each edit. The live content lives on
    PlotUpdate.content. Version numbers are sequential per parent update.
    """

    parent = models.ForeignKey(
        PlotUpdate,
        on_delete=models.CASCADE,
        related_name="versions",
    )

    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]  # noqa: RUF012


# ---------------------------------------------------------------------------
# PlotStoryVersion
# ---------------------------------------------------------------------------


class PlotStoryVersion(AbstractVersion):
    """An earlier Story so far, kept each time the story changes.

    Stores the OLD text and who replaced it. The first save makes a version
    too, with empty text, because the newest number tells an open editor or
    form whether the story has changed since.
    """

    parent = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="story_versions",
    )

    class Meta(AbstractVersion.Meta):
        unique_together = [("parent", "version_number")]  # noqa: RUF012


# ---------------------------------------------------------------------------
# ThreadLink
# ---------------------------------------------------------------------------


class ThreadLink(models.Model):
    """Directional sequel or related-story connection between two PlotThreads.

    Sequel links (link_type="sequel") are unidirectional, creator-initiated,
    and immediately accepted.

    Related links (link_type="related") require acceptance from the to_thread's
    creator. On acceptance, a mirrored reverse link is created automatically.
    Staff may accept any pending related link.
    """

    class LinkType(models.TextChoices):
        SEQUEL = "sequel", "Sequel"
        RELATED = "related", "Related"

    from_thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="outgoing_links",
    )
    to_thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="incoming_links",
    )
    link_type = models.CharField(
        max_length=8,
        choices=LinkType.choices,
        default=LinkType.RELATED,
    )
    created_by = models.ForeignKey(
        "objects.ObjectDB",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by_name = models.CharField(max_length=255, blank=True)
    is_accepted = models.BooleanField(
        default=False,
        help_text="True for sequel links (immediate) or accepted related links.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("from_thread", "to_thread")]  # noqa: RUF012
        ordering = ["created_at"]  # noqa: RUF012

    def __str__(self):
        status = "accepted" if self.is_accepted else "pending"
        return f"{self.from_thread} —[{self.link_type}/{status}]→ {self.to_thread}"

    @classmethod
    def create_sequel(cls, sequel, predecessor, actor):
        from evennia_plots.activity import Kind, occurrence, stage

        if sequel.pk == predecessor.pk:
            raise PermissionDenied("A plot cannot be a sequel to itself.")

        def write(plots):
            new, old = plots[sequel.pk], plots[predecessor.pk]
            if not new.can_manage(actor) or not old.can_view(actor):
                raise PermissionDenied("You cannot link those plots.")
            if any(plot.status == PlotThread.Status.ARCHIVED for plot in (new, old)):
                raise PermissionDenied("Archived plots cannot gain sequel links.")
            link, created = cls.objects.get_or_create(
                from_thread=new,
                to_thread=old,
                defaults={
                    "link_type": cls.LinkType.SEQUEL,
                    "created_by": actor,
                    "created_by_name": actor.key,
                    "is_accepted": True,
                },
            )
            if created:
                stage(occurrence(Kind.SEQUEL, old, actor, subject_id=link.pk))
            return link, created

        return with_plot_writers((sequel.pk, predecessor.pk), write)

    def accept(self, accepted_by=None):
        """Accept a pending related link and create the mirrored reverse link.

        Args:
            accepted_by: ObjectDB character accepting the link (optional).
        """
        self.is_accepted = True
        self.save(update_fields=["is_accepted"])
        ThreadLink.objects.get_or_create(
            from_thread=self.to_thread,
            to_thread=self.from_thread,
            defaults={
                "link_type": self.LinkType.RELATED,
                "created_by": accepted_by,
                "created_by_name": accepted_by.key if accepted_by else "System",
                "is_accepted": True,
            },
        )
        plot_signals.thread_link_accepted.send(sender=type(self), link=self)


# ---------------------------------------------------------------------------
# Bridge models (relocated from the hub's links layer — forced divergence)
# ---------------------------------------------------------------------------
# These would live in a shared links/bridges layer in a monorepo, but evennia
# spoke contribs own their bridges so they install without requiring every
# sibling contrib. All cross-system FK edges are integer soft-references;
# cascade compensation is registered in PlotsConfig.ready() via
# evennia_links.connect_soft_ref_cleanup.
# ---------------------------------------------------------------------------


class ScenePlotLink(AbstractAuthoredLink):
    """Links a Scene (integer soft-ref) to a PlotThread.

    On creation fires the scene_linked_to_thread signal so that
    PlotsConfig.ready() can auto-create PlotParticipant records for each
    seated (participant-role) active SceneParticipant of the linked scene.

    The scene reference is an integer soft-ref (scene_id); no DB dependency
    on the scenes app. Hard-deletion of a Scene is compensated by the
    connect_soft_ref_cleanup hook registered in PlotsConfig.ready().

    Uniqueness: one link per (scene_id, thread) pair.
    """

    scene_id = models.PositiveBigIntegerField(
        db_index=True,
        help_text="PK of the Scene linked to this plot thread.",
    )
    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="scene_links",
    )

    link_fields = ("scene_id", "thread")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("scene_id", "thread")]  # noqa: RUF012

    def __str__(self):
        return f"Scene #{self.scene_id} ↔ PlotThread #{self.thread_id}"

    @classmethod
    def create_link(cls, scene, thread, linked_by=None, *, story_thread=None):
        """Create a whole-plot or story-scoped link through the parent writer."""
        from evennia_plots.linked_subjects import Kind, create_link

        legacy = super().create_link
        return create_link(
            Kind.SCENE,
            scene,
            thread,
            linked_by,
            story_thread,
            legacy_create=lambda current, value, flags: legacy(
                value.pk, current, linked_by=linked_by, **flags
            ),
            flags=lambda obj: {},
            signal=lambda current, value: plot_signals.scene_linked_to_thread.send(
                sender=cls,
                thread=current,
                scene=value,
                linked_by=linked_by,
            ),
        )


class PlotCalendarLink(AbstractAuthoredLink):
    """Links a PlotThread to a CalendarEvent (integer soft-ref).

    advance_notice_met is evaluated and stored at link-creation time: True if
    the event's scheduled_time is at least 7 days after the moment of linking.
    Used by PlotThread._compute_bonus_xp() to award the +3 XP bonus.

    Uniqueness: one link per (thread, event_id) pair.
    """

    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="calendar_links",
    )
    event_id = models.PositiveBigIntegerField(
        db_index=True,
        help_text="PK of the CalendarEvent linked to this plot thread.",
    )
    advance_notice_met = models.BooleanField(
        default=False,
        help_text=(
            "True if the event was scheduled 7+ days after this link was created. "
            "Evaluated at link-creation time; used for the +3 XP bonus."
        ),
    )

    link_fields = ("thread", "event_id")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("thread", "event_id")]  # noqa: RUF012

    def __str__(self):
        notice = " [notice met]" if self.advance_notice_met else ""
        return f"PlotThread #{self.thread_id} ↔ CalendarEvent #{self.event_id}{notice}"

    @classmethod
    def create_link(cls, thread, event, linked_by=None, *, story_thread=None):
        """Create a whole-plot or story-scoped link through the parent writer."""
        from evennia_plots.linked_subjects import Kind, create_link

        legacy = super().create_link
        return create_link(
            Kind.EVENT,
            event,
            thread,
            linked_by,
            story_thread,
            legacy_create=lambda current, value, flags: legacy(
                current, value.pk, linked_by=linked_by, **flags
            ),
            flags=lambda obj: {
                "advance_notice_met": obj.scheduled_time - timezone.now() >= timedelta(days=7)
            },
            signal=lambda current, value: plot_signals.event_linked_to_thread.send(
                sender=cls,
                thread=current,
                event=value,
                linked_by=linked_by,
            ),
        )


class PlotBoardLink(AbstractAuthoredLink):
    """Links a PlotThread to a board Post (integer soft-ref).

    IC-board posts count toward the cutscene bonus (+1 XP) in
    PlotThread._compute_bonus_xp(). is_ic_post is captured at link-creation
    time from post.board.board_type so that the bonus check does not require
    traversing the post FK after deletion.

    Uniqueness: one link per (thread, post_id) pair.
    """

    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="board_links",
    )
    post_id = models.PositiveBigIntegerField(
        db_index=True,
        help_text="PK of the board Post linked to this plot thread.",
    )
    is_ic_post = models.BooleanField(
        default=False,
        help_text=(
            "True if the linked post belonged to an IC-type board at link-creation "
            "time. Used by _compute_bonus_xp() to award the +1 cutscene bonus."
        ),
    )

    link_fields = ("thread", "post_id")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("thread", "post_id")]  # noqa: RUF012

    def __str__(self):
        return f"PlotThread #{self.thread_id} ↔ Post #{self.post_id}"

    @classmethod
    def create_link(cls, thread, post, linked_by=None, *, story_thread=None):
        """Create a whole-plot or story-scoped link through the parent writer."""
        from evennia_plots.linked_subjects import Kind, create_link

        legacy = super().create_link
        return create_link(
            Kind.POST,
            post,
            thread,
            linked_by,
            story_thread,
            legacy_create=lambda current, value, flags: legacy(
                current, value.pk, linked_by=linked_by, **flags
            ),
            flags=lambda obj: {"is_ic_post": obj.board.board_type == "ic"},
            signal=lambda current, value: plot_signals.post_linked_to_thread.send(
                sender=cls,
                thread=current,
                post=value,
                linked_by=linked_by,
            ),
        )


class StorySceneLink(AbstractAuthoredLink):
    """A linked scene whose visibility is bounded by a story thread."""

    story_thread = models.ForeignKey(
        StoryThread, on_delete=models.CASCADE, related_name="scene_links"
    )
    scene_id = models.PositiveBigIntegerField(db_index=True)
    link_fields = ("story_thread", "scene_id")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("story_thread", "scene_id")]  # noqa: RUF012


class StoryBoardLink(AbstractAuthoredLink):
    """A linked board post whose visibility is bounded by a story thread."""

    story_thread = models.ForeignKey(
        StoryThread, on_delete=models.CASCADE, related_name="board_links"
    )
    post_id = models.PositiveBigIntegerField(db_index=True)
    is_ic_post = models.BooleanField(default=False)
    link_fields = ("story_thread", "post_id")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("story_thread", "post_id")]  # noqa: RUF012


class StoryCalendarLink(AbstractAuthoredLink):
    """A linked calendar event whose visibility is bounded by a story thread."""

    story_thread = models.ForeignKey(
        StoryThread, on_delete=models.CASCADE, related_name="calendar_links"
    )
    event_id = models.PositiveBigIntegerField(db_index=True)
    advance_notice_met = models.BooleanField(default=False)
    link_fields = ("story_thread", "event_id")

    class Meta(AbstractAuthoredLink.Meta):
        unique_together = [("story_thread", "event_id")]  # noqa: RUF012


class PlotBonusCredit(models.Model):
    """Per-(PlotThread, character) eligibility row for plot thread bonus XP.

    The XP batch creates one row for each PlotParticipant when a concluded
    PlotThread with bonus_xp_computed > 0 is processed. The row's pk is used
    as XPLog.source_ref_id for the THREAD_BONUS award, providing idempotency
    via XPLog's (source_type, source_ref_id) constraint.

    character_id is an integer soft-reference so PlotBonusCredit has no DB
    dependency on ObjectDB beyond the thread FK.
    """

    thread = models.ForeignKey(
        PlotThread,
        on_delete=models.CASCADE,
        related_name="bonus_credits",
        help_text="The PlotThread that generated this bonus credit.",
    )
    character_id = models.PositiveIntegerField(
        db_index=True,
        help_text="ObjectDB pk of the character who receives the bonus credit.",
    )
    character_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalized character name for display after deletion.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("thread", "character_id")]  # noqa: RUF012
        ordering = ["created_at"]  # noqa: RUF012

    def __str__(self):
        return f"PlotBonusCredit: {self.character_name} ← PlotThread #{self.thread_id}"


class PlotActivity(models.Model):
    """Immutable routing evidence for one committed plot or thread occurrence."""

    class Kind(models.TextChoices):
        IC = "ic", "IC update"
        OOC = "ooc", "OOC note"
        STORY = "story", "Story so far updated"
        OPENED = "opened", "Thread opened"
        ACCEPTED = "accepted", "Thread accepted"
        REOPENED = "reopened", "Thread reopened"
        RESOLVED = "resolved", "Thread resolved"
        DROPPED = "dropped", "Thread dropped"
        CLOSED = "closed", "Thread became a loose end"
        CARRIED = "carried", "Thread carried"
        CONCLUDED = "concluded", "Plot concluded"
        ARCHIVED = "archived", "Plot archived"
        SEQUEL = "sequel", "New sequel"
        SCENE = "scene", "Scene linked"
        POST = "post", "Board post linked"
        EVENT = "event", "Calendar event linked"
        LORE = "lore", "Lore linked"

    plot = models.ForeignKey(PlotThread, on_delete=models.CASCADE, related_name="+")
    thread = models.ForeignKey(StoryThread, null=True, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    subject_id = models.PositiveBigIntegerField(null=True)
    subject_app = models.CharField(max_length=100, blank=True)
    actor_ids = models.JSONField(default=list)
    occurred_at = models.DateTimeField(default=timezone.now)


class PlotNoticeReceipt(models.Model):
    """Dispatch state for an explicit thread or ownership transition."""

    class Kind(models.TextChoices):
        REQUEST = "request", "Thread request"
        ACCEPT = "accept", "Request accepted"
        DECLINE = "decline", "Request declined"
        GRANT = "grant", "Ownership granted"
        FOLLOW = "follow", "Followed activity"

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        INBOX = "inbox", "Inbox owns delivery"
        SUPPRESSED = "suppressed", "Suppressed"
        STANDALONE_OFFLINE = "standalone_offline", "Offline in standalone mode"
        ATTEMPTING = "attempting", "Standalone claim"
        FALLBACK_DELIVERED = "fallback_delivered", "Delivered standalone"
        UNCERTAIN = "uncertain", "Standalone write started without confirmation"
        MANAGED_PENDING = "managed_pending", "Overlap pending"
        MANAGED_ATTEMPTING = "managed_attempting", "Overlap standalone claim"
        MANAGED_OFFLINE = "managed_offline", "Overlap offline in standalone mode"
        MANAGED_FALLBACK_DELIVERED = "managed_fallback", "Overlap delivered standalone"
        MANAGED_UNCERTAIN = "managed_uncertain", "Overlap standalone write uncertain"
        MANAGED_INBOX = "managed_inbox", "Overlap retained in Inbox"

    character = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE, related_name="+")
    plot = models.ForeignKey(PlotThread, on_delete=models.CASCADE, related_name="+")
    thread = models.ForeignKey(StoryThread, null=True, on_delete=models.CASCADE, related_name="+")
    owner = models.ForeignKey(PlotOwner, null=True, on_delete=models.CASCADE, related_name="+")
    activity = models.ForeignKey(
        PlotActivity, null=True, on_delete=models.CASCADE, related_name="+"
    )
    actor_id = models.PositiveBigIntegerField(null=True)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    event_key = models.CharField(max_length=96)
    occurred_at = models.DateTimeField(default=timezone.now)
    state = models.CharField(max_length=24, choices=State.choices, default=State.PENDING)
    suppressed_accounts = models.JSONField(default=list)
    claim = models.UUIDField(null=True)
    last_attempt = models.DateTimeField(null=True)

    class Meta:
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=["character", "event_key"], name="plots_notice_character_event"
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind="follow", activity__isnull=False, actor_id__isnull=True)
                    | (~Q(kind="follow") & Q(activity__isnull=True, actor_id__isnull=False))
                ),
                name="plots_notice_activity_shape",
            ),
        ]
        indexes = [  # noqa: RUF012
            models.Index(
                fields=["character", "state", "last_attempt", "id"],
                name="plots_notice_pending",
            )
        ]


class PlotFollow(models.Model):
    """A private explicit subscription of one character."""

    character = models.ForeignKey("objects.ObjectDB", on_delete=models.CASCADE, related_name="+")
    plot = models.ForeignKey(PlotThread, on_delete=models.CASCADE, related_name="follows")
    story_thread = models.ForeignKey(
        StoryThread, null=True, blank=True, on_delete=models.CASCADE, related_name="follows"
    )
    detail = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=("character", "plot"),
                condition=Q(story_thread__isnull=True),
                name="plots_unique_plot_follow",
            ),
            models.UniqueConstraint(
                fields=("character", "plot", "story_thread"),
                condition=Q(story_thread__isnull=False),
                name="plots_unique_story_follow",
            ),
        ]


class StoryThreadMute(models.Model):
    """A private, per-character mute for inherited activity on one story thread."""

    character = models.ForeignKey(
        "objects.ObjectDB", on_delete=_cascade_story_thread_mutes, related_name="+"
    )
    thread = models.ForeignKey(
        StoryThread, on_delete=_cascade_story_thread_mutes, related_name="thread_mutes"
    )

    class Meta:
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=("character", "thread"), name="plots_unique_story_thread_mute"
            )
        ]


class TopicLinkWitness(models.Model):
    """Immutable direct-link endpoints for an overlap-capable activity."""

    activity = models.OneToOneField(PlotActivity, on_delete=models.CASCADE, related_name="+")
    bridge = models.CharField(max_length=100)
    bridge_created_at = models.DateTimeField()
    subject = models.CharField(max_length=100)
    subject_id = models.PositiveBigIntegerField()
    subject_created_at = models.DateTimeField()
    actor_ids = models.JSONField(default=list)
