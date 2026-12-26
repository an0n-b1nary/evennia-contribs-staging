# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Character and Room mixins for ``+readmode``, reading at your own pace.

Put ``ReadModeCharacterMixin`` directly below any mixin that filters or formats
incoming text, so what waits is exactly what would have been shown::

    from evennia_accessibility.typeclasses import ReadModeCharacterMixin

    class Character(SocialCharacterMixin, PosingCharacterMixin,
                     ReadModeCharacterMixin, DefaultCharacter):
        ...

``ReadModeRoomMixin`` marks readers in the room listing. A room that already
uses ``PosingRoomMixin`` doesn't need it.
"""

import json
import re
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils.translation import gettext as _
from evennia.objects.models import ObjectDB
from evennia.objects.objects import DefaultObject
from evennia.utils import logger
from evennia.utils.ansi import raw, strip_ansi
from evennia.utils.utils import iter_to_str, make_iter

from evennia_links import room_lines
from evennia_links.rooms import active_scene_reference

from .accessibility import uses_screenreader

READING_MARKER = "(reading at own pace)"

# What waits: poses, says, combat and contest room lines, crafted emissions and
# movement. Everything else, typed or not, is live. "combat" and "contest" come
# only from marked room lines, so private results of either stay live.
QUEUED_KINDS = frozenset(
    {"pose", "say", "combat", "contest", "crafting_event", "move", "traverse", "teleport"}
)

WEB_LINK = re.compile(r"\|lu.*?\|lt(.*?)\|le", re.DOTALL)


@dataclass
class Reading:
    """What one ``read_queued`` call delivered."""

    delivered: int = 0
    remaining: int = 0
    failed: bool = False
    scenes: list = field(default_factory=list)


def queue_limit():
    """The most lines one queue holds (``ACCESSIBILITY_READ_QUEUE_LIMIT``)."""
    return max(1, int(getattr(settings, "ACCESSIBILITY_READ_QUEUE_LIMIT", 200)))


class ReadModeCharacterMixin:
    """Character mixin that holds room lines for a player reading at their own pace.

    Lines are held per account and character. Any doubt or error delivers the
    line live, so nothing is lost.
    """

    def _reading_account(self):
        """The connected account that has read mode on, or None."""
        account = self.account
        # An account can outlive its sessions here after a crash.
        if account and self.sessions.count() and account.options.get("read_mode", False):
            return account
        return None

    @property
    def reading_marker(self):
        """What others see beside the name while the player reads at their own pace."""
        return READING_MARKER if self._reading_account() else ""

    def msg(self, text=None, from_obj=None, session=None, options=None, **kwargs):
        """Hold a room line for later, or pass the message on unchanged."""
        if self._hold(text, from_obj, session, options, kwargs):
            return
        super().msg(text=text, from_obj=from_obj, session=session, options=options, **kwargs)

    # -----------------------------------------------------------------
    # Holding
    # -----------------------------------------------------------------

    def _hold(self, text, from_obj, session, options, kwargs):
        """Queue the line if it should wait. Returns True when it is held."""
        held = False
        event = None
        try:
            account = self._reading_account()
            if account is None or options or kwargs:
                return False
            if not (isinstance(text, tuple) and len(text) == 2 and isinstance(text[1], dict)):
                return False
            body, opts = text
            if not isinstance(body, str) or not body:
                return False
            marks = room_lines.current()
            if session and marks.event is None:
                return False  # A reply to one session.
            if (marks.kind or opts.get("type")) not in QUEUED_KINDS:
                return False
            event = marks.event
            seen = self.ndb.reading_event
            if event is not None and seen and seen[0] is event:
                return seen[1]  # Another session's copy of the same line.
            with transaction.atomic():
                held = not self._is_live(account, body, opts, from_obj, marks)
                if held:
                    self._append_line(account, body, opts)
        except Exception as exc:
            # The exception may quote private room text.
            logger.log_err(f"evennia_accessibility: line not queued ({type(exc).__name__}).")
            held = False
        if event is not None:
            self.ndb.reading_event = (event, held)
        return held

    def _is_live(self, account, body, opts, from_obj, marks):
        """True if a line of a queued kind should still arrive at once."""
        from .models import ReadingFollow

        # An Account's pk can equal an unrelated object's.
        senders = marks.by | {o.pk for o in make_iter(from_obj) if isinstance(o, ObjectDB)}
        if self.pk in senders | marks.about or from_obj == account:
            return True
        follows = ReadingFollow.objects.filter(
            account_id=account.pk, character_id=self.pk, target_id__in=senders
        ).select_related("target")
        if any(self._can_see(follow.target) for follow in follows):
            return True
        if account.options.get("read_names_live", True) and self._names_me(body):
            return True
        # Options JSON would change can't be replayed as they were sent.
        try:
            return json.loads(json.dumps(opts)) != opts
        except (TypeError, ValueError):
            return True

    def _can_see(self, target):
        """A follow must not reveal a speaker the reader can't see."""
        try:
            return bool(target.access(self, "view"))
        except Exception:
            return False

    def _names_me(self, body):
        """True if the text has the character's key or an alias as whole words."""
        # strip_ansi keeps a web link's address and drops the label players see.
        plain = strip_ansi(WEB_LINK.sub(r"\1", body))
        names = [name.strip() for name in (self.key, *self.aliases.all()) if name]
        # Not \b, which fails on a name that ends in punctuation.
        return any(
            re.search(rf"(?<!\w){re.escape(name)}(?!\w)", plain, re.IGNORECASE)
            for name in names
            if name
        )

    def _append_line(self, account, body, opts):
        """Add one line and drop the oldest past the limit."""
        from .models import QueuedLine, ReadingQueue

        room = self.location
        queue, _created = ReadingQueue.objects.get_or_create(
            account_id=account.pk, character_id=self.pk
        )
        queue.lines.create(
            room_ref=room.pk if room else None,
            room_name=strip_ansi(room.get_display_name(self))[:255] if room else "",
            scene_ref=active_scene_reference(room),
            text=body,
            options=opts,
        )
        stale = list(queue.lines.order_by("-pk").values_list("pk", flat=True)[queue_limit() :])
        if stale:
            QueuedLine.objects.filter(pk__in=stale).delete()
            ReadingQueue.objects.filter(pk=queue.pk).update(dropped=F("dropped") + len(stale))

    # -----------------------------------------------------------------
    # Reading
    # -----------------------------------------------------------------

    def _reading_queue(self):
        """This account's queue as this character, as a queryset of at most one."""
        from .models import ReadingQueue

        account_id = self.account.pk if self.account else None
        return ReadingQueue.objects.filter(account_id=account_id, character_id=self.pk)

    def unread_count(self):
        """How many lines are waiting for this account as this character."""
        from .models import QueuedLine

        return QueuedLine.objects.filter(queue__in=self._reading_queue()).count()

    def dropped_count(self):
        """How many lines the size limit dropped since the last read."""
        queue = self._reading_queue().first()
        return queue.dropped if queue else 0

    def read_queued(self, count=None):
        """Show the oldest waiting lines and remove them from the queue.

        Lines go to every session of the character, exactly as they were sent.
        One that can't be delivered stays queued with everything after it.

        Args:
            count (int, optional): How many lines to show. All of them if omitted.

        Returns:
            Reading: What was delivered and how much is left.
        """
        if not self.sessions.count():
            return Reading(remaining=self.unread_count())
        result = Reading()
        with transaction.atomic():
            queue = self._reading_queue().select_for_update().first()
            if queue is None:
                return result
            plain = uses_screenreader(self)
            delivered = []
            try:
                if queue.dropped:
                    lines = "line was" if queue.dropped == 1 else "lines were"
                    super().msg(
                        f"{queue.dropped} older {lines} dropped because the queue was full."
                    )
                    queue.dropped = 0
                    queue.save(update_fields=["dropped"])
                for line in queue.lines.all()[:count]:
                    super().msg(text=(self._render_line(line, plain), dict(line.options)))
                    delivered.append(line)
            except Exception as exc:
                logger.log_err(f"evennia_accessibility: reading stopped ({type(exc).__name__}).")
                result.failed = True
            queue.lines.filter(pk__in=[line.pk for line in delivered]).delete()
            result.delivered = len(delivered)
            result.remaining = queue.lines.count()
            result.scenes = list(dict.fromkeys(x.scene_ref for x in delivered if x.scene_ref))
        return result

    def _render_line(self, line, plain):
        """The stored text, labelled when it comes from another room."""
        text = raw(strip_ansi(line.text)) if plain else line.text
        if not line.room_name or line.room_ref == getattr(self.location, "pk", None):
            return text
        room = raw(line.room_name)
        return f"From {room}:\n{text}" if plain else f"|w[From {room}]|n\n{text}"

    def at_post_puppet(self, **kwargs):
        """Called after an Account puppets this Character. Mentions unread lines."""
        super().at_post_puppet(**kwargs)
        unread = self.unread_count()
        if unread:
            lines = "line" if unread == 1 else "lines"
            self.msg(f"You have {unread} unread {lines}. Use |w+next|n or |w+catchup|n.")


class ReadModeRoomMixin:
    """Room mixin that marks readers in the stock character listing.

    A parent class that lists characters its own way (such as evennia_posing's)
    keeps its listing and shows ``reading_marker`` itself.
    """

    def get_display_characters(self, looker, **kwargs):
        """The stock listing, with the reading marker after each reader's name."""
        parent = super().get_display_characters
        if parent.__func__ is not DefaultObject.get_display_characters:
            return parent(looker, **kwargs)
        names = []
        for char in self.filter_visible(
            self.contents_get(content_type="character"), looker, **kwargs
        ):
            marker = getattr(char, "reading_marker", "")
            name = char.get_display_name(looker, **kwargs)
            names.append(f"{name} {marker}" if marker else name)
        if not names:
            return ""
        return f"|w{_('Characters')}:|n {iter_to_str(names, endsep=_(', and'))}"
