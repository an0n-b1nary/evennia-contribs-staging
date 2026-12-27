# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Declared filters in a list command: `+command/list <filter>=<value>`.

One filter at a time. See ``list_filters`` for the declaration, and show the
result with ``game_paging.page_list``.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Q
from django.urls import NoReverseMatch, reverse

from .list_filters import GAME, FilterContext, FilterError


@dataclass(frozen=True)
class GameQuery:
    """What a command asked for.

    `condition()` works the filter out again on every call. Call it for each page
    of a list, as what the reader may see can change while the list is open.

    `params` are the same filter's web parameters. `text` names the filter, and
    is empty when there is none. It holds what was typed: show it through
    ``game_text.plain``.
    """

    condition: Callable[[], Q] = Q
    params: dict[str, str] = field(default_factory=dict)
    text: str = ""


def _context(filters, caller):
    from evennia.objects.models import ObjectDB

    character = caller if isinstance(caller, ObjectDB) else None
    return FilterContext(filters.model, GAME, character=lambda: character)


def _condition(filters, item, raw, caller):
    return lambda: filters.resolve(item, raw, _context(filters, caller))


def read_query(filters, caller, args):
    """Read `<filter>=<value>`, or a yes or no filter's bare name.

    Raises:
        FilterError: Show its `message`, and no list.
    """
    args = (args or "").strip()
    if not args:
        return GameQuery()
    name, equals, raw = args.partition("=")
    name, raw = name.strip().lower(), raw.strip()
    item = filters.offered(GAME).get(name)
    if item is None:
        raise FilterError(f"No such filter. This list takes: {filter_help(filters)}")
    if not item.takes_value and not equals:
        raw = "1"
    condition = _condition(filters, item, raw, caller)
    if condition() is None:
        if item.takes_value:
            raise FilterError(f"Give it a value, such as {item.example}.")
        raise FilterError(f"Type it on its own, such as {item.example}.")
    text = f"{name}={filters.shown(item, raw)}" if item.takes_value else name
    return GameQuery(condition, {name: raw}, text)


def text_query(filters, caller, text, *, name="q"):
    """Read the whole of `text` as a search. Blank text filters nothing.

    Raises:
        FilterError: Show its `message`, and no list.
    """
    text = (text or "").strip()
    item = filters.offered(GAME)[name]
    condition = _condition(filters, item, text, caller)
    if condition() is None:
        return GameQuery()
    return GameQuery(condition, {name: text}, f'"{filters.shown(item, text)}"')


def filter_help(filters):
    """Return the filters the game offers: "by=<name>, tag=<name>"."""
    return ", ".join(item.example for item in filters.offered(GAME).values())


def query_url(route, params):
    """Return the address of the same list on the web, or "" without that page."""
    try:
        path = reverse(route)
    except NoReverseMatch:
        return ""
    # The webclient would make its own link of a "www." inside this one.
    query = urlencode(params).replace(".", "%2E")
    site = getattr(settings, "SITE_URL", "").rstrip("/")
    return f"{site}{path}?{query}" if query else f"{site}{path}"
