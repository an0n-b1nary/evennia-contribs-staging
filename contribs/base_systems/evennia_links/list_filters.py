# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Filters a list declares once, for its web page, its API and its game command.

A filter turns the text someone typed into a condition, or refuses it. Every
surface asks the same filter, so all three find the same records::

    TICKET_FILTERS = ListFilters(
        Ticket,
        Text("q", "Search", fields=("title",)),
        Person("by", "From", stored="author_name", character="author"),
        Tag("tag", "Tag"),
    )

``web_filters``, ``api_filters`` and ``game_filters`` read the declaration.

An installed partner adds a filter of its own through ``collect_list_filters``.
It connects with the list's model as `sender` and returns ``{name: filter}``.
Hand back filters built at import, and look things up in ``condition``.
"""

import datetime
import logging
import re
from dataclasses import dataclass
from functools import cached_property

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.dispatch import Signal
from django.utils.dateparse import parse_datetime

from .collect import collect_dicts

logger = logging.getLogger("evennia")

WEB, API, GAME = "web", "api", "game"
EVERYWHERE = (WEB, API, GAME)
ME = "me"
MAX_VALUE_LENGTH = 255

# Sent with the list's model as `sender`. Receivers return {name: Filter}.
collect_list_filters = Signal()

_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class FilterError(ValidationError):
    """A value a filter can't use.

    Show `message`, not ``str(error)``, which adds brackets. The message is a
    fixed text: never put the typed value in it.
    """


def _whole(raw):
    # iexact only ignores the case of ASCII letters on SQLite. iregex does it for all.
    return rf"\A{re.escape(raw)}\Z"


def _any(fields, pattern):
    condition = Q()
    for field in fields:
        condition |= Q(**{f"{field}__iregex": pattern})
    return condition


class FilterContext:
    """Which list is being filtered, where, and for whom.

    Args:
        model (Model): What the list holds.
        surface (str): WEB, API or GAME.
        character (callable, optional): Returns the viewer's character or None.
            On the web this may be one the account doesn't own, so a filter over
            private records applies its own rule.
        staff (callable, optional): Returns True when a web or API request passes
            the game's web staff policy. Always False in the game, where a
            filter checks its own staff lock.
        account (callable, optional): Returns the web or API user.

    The callables are asked once, and only if a filter needs the answer.
    """

    def __init__(
        self,
        model,
        surface,
        *,
        character=lambda: None,
        staff=lambda: False,
        account=lambda: None,
    ):
        self.model = model
        self.surface = surface
        self._character = character
        self._staff = staff
        self._account = account

    @cached_property
    def character(self):
        return self._character()

    @cached_property
    def staff(self):
        return self._staff()

    @cached_property
    def account(self):
        return self._account()

    def matching(self, *conditions, **lookups):
        """Return a condition for the records that match all of these at once.

        It is a subquery, so a record with two matching tags is still one row,
        and lookups over one relation are tested against the same related row.
        """
        found = self.model._base_manager.filter(*conditions, **lookups)
        return Q(pk__in=found.values("pk"))


def request_context(model, surface, request):
    """Return the context of a web or API request. `request` may be None."""
    from .characters import web_character
    from .permissions import is_staff_user

    user = getattr(request, "user", None)
    return FilterContext(
        model,
        surface,
        character=lambda: web_character(user),
        staff=lambda: is_staff_user(request),
        account=lambda: user,
    )


class Filter:
    """One filter. Subclass it and write ``condition``.

    Args:
        name (str): What people type, in lower case: "by".
        label (str): What a web page calls it: "Host".
        hint (str, optional): Stands for the value in help: "<name>".
        surfaces (tuple, optional): Where the list offers it.
    """

    takes_value = True

    def __init__(self, name, label, *, hint="<name>", surfaces=EVERYWHERE):
        self.name = name
        self.label = label
        self.hint = hint
        self.surfaces = surfaces

    @property
    def example(self):
        """How the filter is typed in the game."""
        return f"{self.name}={self.hint}" if self.takes_value else self.name

    def condition(self, raw, context):
        """Return a Q for `raw`, or None if `raw` leaves the filter off.

        Raises:
            FilterError: `raw` isn't a value this filter can use.
        """
        raise NotImplementedError

    def shown(self, raw):
        """Return the value as a chip or heading shows it, from `raw` alone."""
        return raw

    def input_type(self, raw):
        """Return the type of the form box that can show `raw`."""
        return "text"


class Text(Filter):
    """Text found anywhere in one of `fields`, ignoring case.

    `web_fields` are searched on the web and in the API only.
    """

    def __init__(self, name, label, *, fields, web_fields=(), hint="<text>", **options):
        super().__init__(name, label, hint=hint, **options)
        self.fields = tuple(fields)
        self.web_fields = tuple(web_fields)

    def condition(self, raw, context):
        fields = self.fields if context.surface == GAME else self.fields + self.web_fields
        return context.matching(_any(fields, re.escape(raw)))


class Person(Filter):
    """The whole name stored on the record, ignoring case.

    A name is never looked up as a character, so it finds only the records that
    carry that name. `me` finds the viewer's own, under any name.

    Args:
        stored (str): Lookup of the stored name.
        character (str): Lookup of the character.
        where (dict, optional): Lookups the same related row must also match.
    """

    def __init__(self, name, label, *, stored, character, where=None, **options):
        super().__init__(name, label, **options)
        self.stored = stored
        self.character = character
        self.where = where or {}

    def condition(self, raw, context):
        if raw.lower() != ME:
            return context.matching(**{f"{self.stored}__iregex": _whole(raw)}, **self.where)
        if context.character is None:
            raise FilterError("You need a character to use me.")
        return context.matching(**{self.character: context.character.pk}, **self.where)


class Tag(Filter):
    """A whole tag name, ignoring case. `fields` may include aliases."""

    def __init__(self, name, label, *, fields=("tags__name",), where=None, **options):
        super().__init__(name, label, **options)
        self.fields = tuple(fields)
        self.where = where or {}

    def condition(self, raw, context):
        return context.matching(_any(self.fields, _whole(raw)), **self.where)


class DateBound(Filter):
    """The start of a range of dates, or its end with ``end=True``. Both are UTC.

    A date on its own covers the whole day. A full ISO date and time is exact.
    """

    def __init__(
        self, name, label, *, field, end=False, hint="<date>", surfaces=(WEB, API), **options
    ):
        super().__init__(name, label, hint=hint, surfaces=surfaces, **options)
        self.field = field
        self.end = end

    def condition(self, raw, context):
        lookup = "lte" if self.end else "gte"
        return context.matching(**{f"{self.field}__{lookup}": self._moment(raw)})

    def _moment(self, raw):
        try:
            # Before parse_datetime, which reads a date on its own as midnight.
            day = datetime.date.fromisoformat(raw)
        except ValueError:
            pass
        else:
            time = datetime.time.max if self.end else datetime.time.min
            return datetime.datetime.combine(day, time, datetime.UTC)
        try:
            moment = parse_datetime(raw)
            if moment is not None:
                if moment.tzinfo is None:
                    return moment.replace(tzinfo=datetime.UTC)
                return moment.astimezone(datetime.UTC)
        except (ValueError, OverflowError):
            pass
        raise FilterError("Give a date, such as 2026-11-01.")

    def input_type(self, raw):
        # A date box shows anything else as blank, and would drop it on submit.
        try:
            is_date = not raw or datetime.date.fromisoformat(raw).isoformat() == raw
        except ValueError:
            is_date = False
        return "date" if is_date else "text"


class Flag(Filter):
    """A yes or no filter: `open` in the game, `?open=1` on the web.

    `where` is a Q, or a function that takes the context and returns one.
    """

    takes_value = False
    ON = ("1", "true", "on", "yes")
    OFF = ("0", "false", "off", "no")

    def __init__(self, name, label, *, where, **options):
        super().__init__(name, label, **options)
        self.where = where

    def condition(self, raw, context):
        raw = raw.lower()
        if raw in self.OFF:
            return None
        if raw not in self.ON:
            raise FilterError("Use 1 to turn this on.")
        return context.matching(self.where(context) if callable(self.where) else self.where)

    def input_type(self, raw):
        return "checkbox"


@dataclass(frozen=True)
class Active:
    """A filter in use, the value typed, and the text that names both."""

    item: Filter
    raw: str
    text: str


@dataclass(frozen=True)
class Reading:
    """What a request asked for. `active` includes filters that are in `errors`."""

    condition: Q
    active: tuple[Active, ...]
    errors: dict[str, str]


class ListFilters:
    """The filters of one list: its own, then those of installed partners."""

    def __init__(self, model, *filters):
        self.model = model
        self._own = {item.name: item for item in filters}

    def offered(self, surface):
        """Return ``{name: filter}`` for one surface. The list's own filters win."""
        provided = collect_dicts(collect_list_filters, sender=self.model)
        filters = {**self._own, **provided, **self._own}
        return {name: item for name, item in filters.items() if surface in item.surfaces}

    def resolve(self, item, raw, context):
        """Return the condition for `raw`, or None if it leaves the filter off.

        Raises:
            FilterError: `raw` can't be used. Never show the whole list instead.
        """
        raw = raw.strip()
        if not raw:
            return None
        if len(raw) > MAX_VALUE_LENGTH:
            raise FilterError("That is too long.")
        if _CONTROLS.search(raw):
            raise FilterError("Use ordinary characters.")
        if self._own.get(item.name) is item:
            return item.condition(raw, context)
        try:
            return item.condition(raw, context)
        except FilterError:
            raise
        except Exception:
            logger.exception("evennia_links: list filter %r raised", item.name)
            raise FilterError("This filter isn't working right now.") from None

    def describe(self, item, raw):
        """Return the text of a chip: "Host: Ana"."""
        if not item.takes_value:
            return item.label
        return f"{item.label}: {self.shown(item, raw)}"

    def shown(self, item, raw):
        """Return the value as text to show. A partner's failure shows it as typed."""
        try:
            return item.shown(raw)
        except Exception:
            if self._own.get(item.name) is item:
                raise
            logger.exception("evennia_links: list filter %r raised", item.name)
            return raw

    def read(self, params, context):
        """Read every filter the surface offers from `params`. Other names are ignored."""
        condition, active, errors = Q(), [], {}
        for name, item in self.offered(context.surface).items():
            raw = (params.get(name) or "").strip()
            try:
                found = self.resolve(item, raw, context)
            except FilterError as error:
                errors[name] = error.message
            else:
                if found is None:
                    continue
                condition &= found
            active.append(Active(item, raw, self.describe(item, raw)))
        return Reading(condition, tuple(active), errors)
