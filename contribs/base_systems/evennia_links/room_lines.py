# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""What a room line is, and whom it concerns, for the ``msg()`` hooks that receive it.

A sender wraps the send::

    with room_lines.marked(kind="combat", by=[attacker], about=[defender]):
        room.msg_contents((text, {"type": "rp_combat"}))

and a receiver's ``msg()`` override reads ``room_lines.current()``. Marks travel
beside the message, never in its text, options or kwargs, so they cannot reach a
player's client. Without a reader they do nothing.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class LineMarks:
    """Marks on the line being delivered. Ids are ``ObjectDB`` primary keys."""

    kind: str = ""  # overrides the message type for readers
    by: frozenset = frozenset()  # whose action this is
    about: frozenset = frozenset()  # whom it is aimed at, or who controls a subject
    event: object = None  # one object per line that is sent to each session separately


_UNMARKED = LineMarks()
_marks = ContextVar("evennia_links_room_line", default=_UNMARKED)


def current():
    """Return the ``LineMarks`` of the line being delivered; empty when unmarked."""
    return _marks.get()


def _ids(people):
    """Object ids from objects or ids, skipping ``None``."""
    return frozenset(int(getattr(one, "pk", one)) for one in people if one is not None)


@contextmanager
def marked(*, kind="", by=(), about=(), event=None):
    """Mark every line sent inside the block.

    Nested blocks merge: ``by`` and ``about`` add up, and an inner ``kind`` or
    ``event`` wins when set.

    Args:
        kind (str): What readers should treat the line as, instead of its type.
        by (iterable): Objects or ids whose action this is.
        about (iterable): Objects or ids it is aimed at, or who control a subject.
        event (object): A fresh object for one line sent to sessions one by one.
    """
    outer = _marks.get()
    token = _marks.set(
        LineMarks(
            kind=kind or outer.kind,
            by=outer.by | _ids(by),
            about=outer.about | _ids(about),
            event=outer.event if event is None else event,
        )
    )
    try:
        yield
    finally:
        _marks.reset(token)
