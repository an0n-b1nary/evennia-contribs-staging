# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Numbered pages for long lists shown in the game.

``page_list`` shows a list in Evennia's pager with a fixed number of rows on a
page, whatever the reader's screen height. Pages load as they are asked for, and
the pager closes by itself on the last one.

Not to be confused with ``pagination``, which splits an in-game book into pages.
"""

import sys

from django.core.paginator import Paginator
from evennia.commands.cmdhandler import CMD_NOINPUT
from evennia.utils.evmore import CmdMore, CmdMoreExit, CmdSetMore, EvMore

from .web_paging import configured_size

# Screenreader support — optional; falls back to always-False when
# evennia-accessibility is not installed.
try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(_caller):
        return False


def game_page_size():
    """Return how many rows an in-game list shows on a page (LINKS_GAME_PAGE_SIZE)."""
    return configured_size("LINKS_GAME_PAGE_SIZE", 10)


def page_list(caller, items, render, *, title, noun, empty, footer="", session=None, per_page=None):
    """Show `items` to `caller` a page at a time, in place of any list still open.

    Args:
        caller (Object or Account): Who reads the list.
        items (QuerySet, list or callable): Everything in the list. A queryset is
            loaded one page at a time, so give it an ordering that never ties. A
            callable returns either one, and is called again for each page.
        render (callable): `render(rows, plain)` returns the text for one page.
            `plain` is True for a screen reader: leave out rules and drawing.
        title (str): Heading of every page.
        noun (tuple): What the list holds, `("entry", "entries")`.
        empty (str): Shown instead of a list when there is nothing in it.
        footer (str, optional): Shown at the end of the last page.
        session (Session, optional): The session that asked.
        per_page (int, optional): Rows on a page, instead of the game's default.
    """
    load = items if callable(items) else lambda: items
    pages = Paginator(load(), per_page or game_page_size())
    if caller.ndb._more:
        # A list without pages opens no pager, so the old one would stay in use.
        caller.ndb._more.page_quit(quiet=True)
    if not pages.count:
        caller.msg(empty)
        return
    if not caller.sessions.get():
        # The pager sends nothing to a caller without a session, but whoever
        # is listening to its messages should still get the list.
        caller.msg(_page_text(pages.page(1), render, title, noun, empty, footer, plain=False))
        return
    ListPager(
        caller,
        pages,
        load,
        render,
        title=title,
        noun=noun,
        empty=empty,
        footer=footer,
        session=session,
    )


def _page_text(page, render, title, noun, empty, footer, plain):
    count = page.paginator.count
    if not count:
        return empty
    total = f"{count} {noun[0] if count == 1 else noun[1]}"
    lines = [
        f"{title}: {total}" if plain else f"|w== {title} ==|n ({total})",
        render(list(page.object_list), plain),
    ]
    where = f"Page {page.number} of {page.paginator.num_pages}."
    if page.has_next():
        # Sighted readers get Evennia's own prompt below the page instead.
        if plain:
            lines.append(
                f"{where} Type n for next, p for previous, t for top, e for end or q to quit."
            )
    elif page.has_previous():
        lines.append(where)
    if footer and not page.has_next():
        lines.append(footer)
    return "\n".join(lines)


class CmdListPager(CmdMore):
    """Turn the pages of an open list.

    The letters need an ordinary key. Evennia 6.0.0 adds system commands twice
    when cmdsets merge, so typing an alias of its own pager command, which has a
    system key, is refused as "More than one match".
    """

    key = "next"
    aliases = [  # noqa: RUF012
        "n",
        "previous",
        "p",
        "top",
        "t",
        "end",
        "e",
        "quit",
        "q",
        "abort",
        "a",
    ]
    # Only the bare word turns a page. "p Bob=hi" or an exit called "top of the
    # stairs" is an ordinary command, which closes the list and runs.
    arg_regex = r"\s*$"

    def func(self):
        if self.cmdstring == "quit":
            # CmdMore would take the whole word for "next".
            self.cmdstring = "q"
        super().func()


class CmdListPagerEnter(CmdMore):
    """Enter on its own shows the next page."""

    key = CMD_NOINPUT
    aliases = []  # noqa: RUF012


class ListPagerCmdSet(CmdSetMore):
    """In use while a list is open. Any other command closes it, then runs."""

    key = "list_pager"

    def at_cmdset_creation(self):
        self.add(CmdListPager())
        self.add(CmdListPagerEnter())
        self.add(CmdMoreExit())


class ListPager(EvMore):
    """Evennia's pager, counting again for each page and closing on the last."""

    def __init__(self, caller, pages, load, render, *, title, noun, empty, footer="", session=None):
        # EvMore shows the first page from its own __init__.
        self._load = load
        self._per_page = pages.per_page
        self._render = render
        self._title = title
        self._noun = noun
        self._empty = empty
        self._footer = footer
        self._plain = uses_screenreader(caller)
        super().__init__(caller, pages, session=session)

    def start(self):
        if self._npages <= 1:
            self.display(show_footer=False)
            return
        self._caller.ndb._more = self
        self._caller.cmdset.add(ListPagerCmdSet)
        self.page_top()

    def page_top(self):
        self._show(0)

    def page_next(self):
        self._show(self._npos + 1)

    def page_back(self):
        self._show(self._npos - 1)

    def page_end(self):
        self._show(sys.maxsize)

    def page_quit(self, quiet=False):
        # EvMore only removes its own cmdset.
        self._caller.cmdset.remove(ListPagerCmdSet)
        super().page_quit(quiet=quiet)

    def _show(self, index):
        # Rows may have come or gone since the last page was shown, and so may the
        # reader's access to them.
        self.init_pages(Paginator(self._load(), self._per_page))
        self._npos = max(0, min(index, self._npages - 1))
        last = self._npos == self._npages - 1
        self.display(show_footer=not last)
        # display() has already quit if the session is gone.
        if last and self._caller.ndb._more is self:
            self.page_quit(quiet=True)

    def display(self, show_footer=True):
        super().display(show_footer=show_footer and not self._plain)

    def page_formatter(self, page):
        # EvMore 6.0.0 ignores its page_formatter argument.
        return _page_text(
            page,
            self._render,
            self._title,
            self._noun,
            self._empty,
            self._footer,
            plain=self._plain,
        )
