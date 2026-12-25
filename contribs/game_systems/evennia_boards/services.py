# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Create, edit and reorder boards.

``+bb``, the website and the Django admin all change boards through this
module, and a game's own code should too. Callers check staff permission.

A board's position is the number players see in ``+bb``. Every write leaves
``Board.order`` equal to it, 1 to N, including on boards that shared an order.
"""

from dataclasses import dataclass

from django.core import signing
from django.db import IntegrityError, router, transaction
from django.utils import timezone

from evennia_boards.integrations.xp import _window_start
from evennia_boards.models import Board, Post, _lock_board_writer

NAME_BLANK = "Give the board a name."
NAME_LENGTH = Board._meta.get_field("name").max_length
NAME_TOO_LONG = f"Board names can be up to {NAME_LENGTH} characters."

_VALUES = {"name", "description", "board_type", "is_read_only", "position"}

_TOKEN_SALT = "boards-type-change-v1"
_TOKEN_SECONDS = 900


class BoardError(ValueError):
    """A refused board change. The message is for the person making it.

    ``field`` is the value at fault: ``name``, ``board_type``, ``position``,
    or None when it is the board itself.
    """

    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


class TypeChangeUnconfirmed(BoardError):
    """A type change that affects recent posts and needs confirming.

    Nothing was saved. Pass ``token`` back to ``update_board`` to confirm.
    ``stale`` is True when a token was given but the number of recent posts
    has changed since.
    """

    def __init__(self, board, target, count, token, stale):
        super().__init__(type_change_text(board, target, count), field="board_type")
        self.board = board
        self.target = target
        self.count = count
        self.token = token
        self.stale = stale


@dataclass(frozen=True)
class BoardChange:
    """The saved board and the names of the values that changed, if any."""

    board: Board
    changed: tuple[str, ...]


def boards_named(name, boards):
    """Return the *boards* called *name*, without regard to case.

    In Python, because SQLite only ignores the case of ASCII letters.
    """
    return [board for board in boards if board.name.casefold() == name.casefold()]


def board_position(board):
    """Return the number *board* has in ``+bb``."""
    return list(Board.objects.values_list("pk", flat=True)).index(board.pk) + 1


def type_change_text(board, target, count):
    """Say what changing a board's type does to its recent posts."""
    one = count == 1
    text = (
        f"Changing {board.name} from {board.get_board_type_display()} to "
        f"{Board.BoardType(target).label} needs confirming. It has {count} "
        f"post{'' if one else 's'} from the past 7 days, and the change applies to "
        f"{'it' if one else 'them'} as well as to later posts. "
        "If this game awards XP for IC posts, "
    )
    if target == Board.BoardType.IC:
        return text + ("it becomes eligible." if one else "they become eligible.")
    return text + (
        "it won't be paid if it hasn't been yet." if one else "any not yet paid won't be."
    )


def validate(board, values, *, using=None):
    """Check *values* without saving them.

    Inside a transaction the locks are kept, so a write that follows gets the
    same answer.

    Args:
        board: The Board to change, or None for a new one.
        values: dict of any of ``name``, ``description``, ``board_type``,
            ``is_read_only`` and ``position``.
        using: Database alias.

    Returns:
        dict: the values that would change, normalized.

    Raises:
        BoardError: if a value is refused or the board is gone.
        TypeError: if *values* has any other name in it.
    """
    using = using or router.db_for_write(Board)
    with transaction.atomic(using=using):
        boards = _lock_boards(using)
        return _changes(boards, _current(boards, board) if board else None, values)


def create_board(
    name,
    description="",
    *,
    board_type=Board.BoardType.OOC,
    is_read_only=False,
    position=None,
    using=None,
):
    """Create a board, last in ``+bb`` unless given a position.

    Raises:
        BoardError: if a value is refused.
    """
    using = using or router.db_for_write(Board)
    values = {
        "name": name,
        "description": description,
        "board_type": board_type,
        "is_read_only": is_read_only,
        "position": position,
    }
    changes = {}
    try:
        with transaction.atomic(using=using):
            boards = _lock_boards(using)
            changes = _changes(boards, None, values)
            position = changes.pop("position")
            board = Board(**changes)
            boards.insert(position - 1, board)
            _renumber(boards, board, using)
            board.save(using=using, force_insert=True)
    except IntegrityError:
        _refuse_taken(changes.get("name"), None, using)
        raise
    return board


def update_board(board, values, *, account_id=None, token="", using=None):
    """Change a board, saving all of *values* or none.

    Args:
        board: The Board to change. It is read again under the lock, so a
            stale or altered instance is fine.
        values: As for ``validate``.
        account_id: Account making the change. A type change is confirmed by
            the account it was previewed for.
        token: The token from an earlier ``TypeChangeUnconfirmed``. A bad or
            expired one counts as none.
        using: Database alias.

    Returns:
        BoardChange: ``changed`` is empty when there was nothing to save.

    Raises:
        TypeChangeUnconfirmed: if the type change affects recent posts and
            isn't confirmed.
        BoardError: if a value is refused or the board is gone.
        TypeError: if *values* has any other name in it.
    """
    using = using or router.db_for_write(Board, instance=board)
    changes = {}
    try:
        with transaction.atomic(using=using):
            boards = _lock_boards(using)
            current = _current(boards, board)
            changes = _changes(boards, current, values)
            changed = tuple(changes)
            if not changed:
                return BoardChange(current, changed)
            if "board_type" in changes:
                # Last, so a preview only appears when everything else would save.
                _confirm_type(current, changes["board_type"], account_id, token, using)
            # The old order, not the one a rename would give: boards sharing
            # an order are listed by name.
            if "position" in changes:
                boards.remove(current)
                boards.insert(changes.pop("position") - 1, current)
            _renumber(boards, current, using)
            for field, value in changes.items():
                setattr(current, field, value)
            # After the others: a rename takes a stronger row lock.
            current.save(using=using, update_fields=[*changes, "order"])
    except IntegrityError:
        if "name" in changes:
            _refuse_taken(changes["name"], board.pk, using)
        raise
    return BoardChange(current, changed)


def token_target(token):
    """Return the type a confirmation token changes a board to.

    Raises:
        BoardError: if the token is invalid or has expired.
    """
    state = _load_token(token)
    if state is None:
        raise BoardError(
            "That token is invalid or has expired. Nothing was changed. "
            "Use |w+bb/type <board>=<ic or ooc>|n for a new one.",
            field="board_type",
        )
    return state["to"]


def _lock_boards(using):
    """Lock every board and return them in ``+bb`` order.

    These are the locks posting and subscribing take, always in pk order, so
    two moves can't deadlock and no post arrives while recent ones are counted.
    """
    # Matches no row, but reserves SQLite's writer before the first read.
    _lock_board_writer(0, using)
    for pk in Board.objects.using(using).order_by("pk").values_list("pk", flat=True):
        _lock_board_writer(pk, using)
    return list(Board.objects.using(using).all())


def _current(boards, board):
    current = next((row for row in boards if row.pk == board.pk), None)
    if current is None:
        raise BoardError("That board no longer exists.")
    return current


def _changes(boards, current, values):
    """Return the normalized values that differ from *current*, or all for a new board."""
    unknown = values.keys() - _VALUES
    if unknown:
        raise TypeError(f"Not a board value: {', '.join(sorted(unknown))}.")
    changes = {}
    if "name" in values or current is None:
        given = values.get("name", "")
        name = " ".join(given.split())
        # A name from before these checks may stay as it is.
        if current is None or current.name not in (given, name):
            _check_name(name, [row for row in boards if row is not current])
            changes["name"] = name
    if "description" in values:
        changes["description"] = values["description"].replace("\r\n", "\n").strip()
    if "board_type" in values:
        if values["board_type"] not in Board.BoardType.values:
            raise BoardError("Choose ic or ooc.", field="board_type")
        changes["board_type"] = values["board_type"]
    if "is_read_only" in values:
        changes["is_read_only"] = values["is_read_only"]
    if "position" in values or current is None:
        last = len(boards) + (current is None)
        position = values.get("position")
        if position is None and current is None:
            position = last
        if position is None or not 1 <= position <= last:
            raise BoardError(f"Choose a position from 1 to {last}.", field="position")
        changes["position"] = position
    if current is None:
        return changes
    if changes.get("position") == boards.index(current) + 1:
        del changes["position"]
    return {
        field: value
        for field, value in changes.items()
        if field == "position" or value != getattr(current, field)
    }


def _check_name(name, others):
    """Refuse a name that is taken or that ``+bb`` can't look up."""
    if not name:
        raise BoardError(NAME_BLANK, field="name")
    if len(name) > NAME_LENGTH:
        raise BoardError(NAME_TOO_LONG, field="name")
    if name.isdigit():
        raise BoardError(
            "A board name can't be only digits, because +bb reads a number as a board's position.",
            field="name",
        )
    if "/" in name or "=" in name:
        raise BoardError(
            "A board name can't contain / or =, because +bb uses them to separate "
            "the parts of a command.",
            field="name",
        )
    if "|" in name or not name.isprintable():
        raise BoardError(
            "A board name can't contain | or unprintable characters, because +bb "
            "couldn't match it as it looks.",
            field="name",
        )
    taken = boards_named(name, others)
    if taken:
        raise _duplicate(taken[0].name)


def _refuse_taken(name, board_id, using):
    """Refuse *name* if the database has it on another board.

    For a save the database refused, which ``_check_name`` can miss when two
    first boards are created at once. Any other cause isn't about the name.
    """
    taken = Board.objects.using(using).filter(name=name).exclude(pk=board_id).first()
    if taken:
        raise _duplicate(taken.name)


def _duplicate(name):
    return BoardError(f"There's already a board called {name}.", field="name")


def _renumber(boards, saving, using):
    """Number *boards* from 1, leaving *saving* for its caller to save."""
    for number, board in enumerate(boards, start=1):
        if board is not saving and board.order != number:
            Board.objects.using(using).filter(pk=board.pk).update(order=number)
        board.order = number


def _confirm_type(board, target, account_id, token, using):
    """Raise unless changing *board* to *target* needs no confirming or *token* confirms it."""
    state = _load_token(token) if token else None
    if state and (state["board"], state["to"], state["account"]) != (board.pk, target, account_id):
        # Even with no recent posts: board numbers shift, so this may be the wrong board.
        raise BoardError(
            "That token is for a different change. Nothing was changed.", field="board_type"
        )
    # The XP batch's own window, so both mean the same 7 days.
    count = (
        Post.objects.using(using)
        .filter(board=board, created_at__gt=_window_start(timezone.now()))
        .count()
    )
    if not count or (state and state["posts"] == count):
        return
    fresh = signing.dumps(
        {"board": board.pk, "to": str(target), "posts": count, "account": account_id},
        salt=_TOKEN_SALT,
        compress=True,
    )
    raise TypeChangeUnconfirmed(board, target, count, fresh, stale=state is not None)


def _load_token(token):
    """Return a confirmation token's contents, or None if it is invalid or has expired."""
    try:
        return signing.loads(token, salt=_TOKEN_SALT, max_age=_TOKEN_SECONDS)
    except signing.BadSignature:
        return None
