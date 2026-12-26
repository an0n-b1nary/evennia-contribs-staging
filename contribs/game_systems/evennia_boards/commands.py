# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Bulletin board command for evennia_boards.

Classic MUSH BBS commands for reading, posting, replying, and managing
board subscriptions. Maps to the Board, Post, Subscription, PostVersion
models defined in evennia_boards.models.

Add to your CharacterCmdSet and AccountCmdSet::

    from evennia_boards.commands import CmdBoard
    self.add(CmdBoard)

Write operations (+bb/post, /reply, /edit) are guarded to require a
puppeted Character. Bare reads (+bb, +bb <board>, +bb <board>/<post>),
+bb/new, +bb/catchup and subscriptions work from Account-level sessions too,
and share one account-wide read state with the website. So do the staff
switches that create, change, archive and restore boards, which go through
evennia_boards.services.
"""

from django.conf import settings
from evennia.commands.default.muxcommand import MuxCommand
from evennia.utils.eveditor import EvEditor

from evennia_links.command_syntax import StrictSwitchMixin

# Screenreader support — optional; falls back to always-False when
# evennia-accessibility is not installed.
try:
    from evennia_accessibility import uses_screenreader
except ImportError:

    def uses_screenreader(_caller):
        return False


def is_staff(character):
    """Check if *character* has boards staff permissions.

    Reads BOARDS_STAFF_LOCK (default ``cmd:perm(Builder)``). Strips the
    ``cmd:`` prefix before calling ``locks.check_lockstring``.
    """
    lock_expr = getattr(settings, "BOARDS_STAFF_LOCK", "cmd:perm(Builder)")
    expr = lock_expr[4:] if lock_expr.startswith("cmd:") else lock_expr
    try:
        return bool(character.locks.check_lockstring(character, expr))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _whole_number(text):
    """Return a typed whole number, or None if it isn't one.

    ``isdigit`` accepts characters like ``²`` that ``int`` refuses, and
    ``int`` refuses numbers thousands of digits long.
    """
    try:
        return int(text) if text.isdecimal() else None
    except ValueError:
        return None


def _lookup_board(arg):
    """Resolve a board by 1-indexed position or case-insensitive name.

    A name also finds an archived board, unless a board in use matches. A
    number never does.

    Returns:
        (Board, None) on success.
        (None, error_str) on failure.
    """
    from evennia_boards.models import Board
    from evennia_boards.services import boards_named

    arg = arg.strip()
    position = _whole_number(arg)
    if position is not None:
        idx = position - 1
        boards = list(Board.objects.all())
        if 0 <= idx < len(boards):
            return boards[idx], None
        return None, f"No board at position {arg}. Use |w+bb|n to list boards."
    named = boards_named(arg, Board.all_objects.all())
    matches = [board for board in named if not board.is_archived]
    if len(matches) > 1:
        return None, f"Multiple boards match '{arg}'. Use the board's number instead."
    matches = matches or named
    if len(matches) > 1:
        return None, _many_archived(arg)
    if not matches:
        return None, f"No board named '{arg}'. Use |w+bb|n to list boards."
    return matches[0], None


def _many_archived(arg):
    return f"Multiple archived boards match '{arg}'. Use the website's archived boards list."


def _archived_text(caller, board):
    """Say a board is archived, and tell staff how to bring it back."""
    text = f"{board.name} is archived."
    return f"{text} Use |w+bb/restore {board.name}|n first." if is_staff(caller) else text


def _lookup_post(board, arg):
    """Resolve a post by post_number on *board* (archived posts appear not found).

    Returns:
        (Post, None) on success.
        (None, error_str) on failure.
    """
    from evennia_boards.models import Post

    post_num = _whole_number(arg)
    if post_num is None:
        return (
            None,
            f"Post number must be an integer. Usage: |w+bb {board.name}/<number>|n",
        )
    try:
        return Post.objects.get(board=board, post_number=post_num), None
    except Post.DoesNotExist:
        return None, f"No post #{post_num} on {board.name}."


def _resolve_account(caller):
    """Return the AccountDB for this caller (Character or Account)."""
    return getattr(caller, "account", caller)


def _requires_character(caller):
    """Return True if caller is a puppeted Character (has an .account attr)."""
    return hasattr(caller, "account")


def _closed_to(caller, board):
    """Return True if *board* is read-only and *caller* isn't staff."""
    return board.is_read_only and not is_staff(caller)


# ---------------------------------------------------------------------------
# EvEditor callbacks
# ---------------------------------------------------------------------------


def _bb_load(caller):
    """Load existing content into the EvEditor buffer (edit mode only)."""
    ctx = caller.attributes.get("boards_editor_context")
    if not ctx:
        return ""
    if ctx.get("mode") == "edit":
        from evennia_boards.models import Post

        try:
            return Post.all_objects.get(pk=ctx["post_pk"]).content
        except Post.DoesNotExist:
            caller.msg("|rError: the post no longer exists.|n")
            return ""
    return ""


def _refuse_closed(caller, board, buffer):
    """Refuse a save on a board that became read-only while the editor was open.

    ``:wq`` drops the buffer even when the save is refused, so the text goes
    back to the player.
    """
    if not _closed_to(caller, board):
        return False
    caller.msg(
        f"{board.name} is read-only. Only staff can post on it. "
        f"Your text was not posted:\n{_as_typed(buffer)}"
    )
    return True


def _as_typed(buffer):
    """Show markup as typed, so the text can be pasted back."""
    return buffer.replace("|", "||")


def _bb_save(caller, buffer):
    """Save the EvEditor buffer, or send the text back if the board is archived."""
    from evennia_boards.models import BoardArchived

    try:
        return _save_buffer(caller, buffer)
    except BoardArchived as refusal:
        caller.msg(
            f"{refusal.board.name} is archived. Your text was not saved:\n{_as_typed(buffer)}"
        )
        return False


def _save_buffer(caller, buffer):
    """Save the EvEditor buffer according to the current context mode."""
    from evennia_links.communication import denial

    blocked = denial(caller, "board")
    if blocked:
        caller.msg(blocked)
        return False
    ctx = caller.attributes.get("boards_editor_context")
    if not ctx:
        caller.msg("|rError: no board editing context found.|n")
        return False

    content = buffer.strip()
    if not content:
        caller.msg("Nothing to save — buffer is empty.")
        return False

    mode = ctx.get("mode")

    if mode == "post":
        from evennia_boards.models import Board, Post

        try:
            board = Board.all_objects.get(pk=ctx["board_pk"])
        except Board.DoesNotExist:
            caller.msg("|rError: the board no longer exists.|n")
            return False
        if _refuse_closed(caller, board, buffer):
            return False
        Post.create_post(board=board, author=caller, title=ctx["title"], content=content)
        caller.msg(f"|gPost created on {board.name}.|n")
        return True

    elif mode == "reply":
        from evennia_boards.models import Board, Post
        from evennia_boards.presentation import PolicyContext

        try:
            board = Board.all_objects.get(pk=ctx["board_pk"])
            parent = Post.all_objects.get(pk=ctx["parent_post_pk"])
        except (Board.DoesNotExist, Post.DoesNotExist):
            caller.msg("|rError: the board or parent post no longer exists.|n")
            return False
        if _refuse_closed(caller, board, buffer):
            return False
        policy = PolicyContext(caller, staff=is_staff(caller))
        parent_view = policy.project(parent)
        inherited_title = (
            f"Re: post #{parent.post_number}"
            if parent_view is None or parent_view.is_placeholder
            else f"Re: {parent.title}"
        )
        Post.create_post(
            board=board,
            author=caller,
            title=inherited_title,
            content=content,
            parent_post=parent,
        )
        caller.msg(f"|gReply posted on {board.name}.|n")
        return True

    elif mode == "edit":
        from evennia_boards.models import Post

        try:
            post = Post.all_objects.get(pk=ctx["post_pk"])
        except Post.DoesNotExist:
            caller.msg("|rError: the post no longer exists.|n")
            return False
        if content == post.content.strip():
            caller.msg("No changes to save.")
            return True
        post.edit(caller, content)
        caller.msg("|gPost updated.|n")
        return True

    caller.msg("|rError: unknown editor mode.|n")
    return False


def _bb_quit(caller):
    """Clean up the board editing context on editor close."""
    caller.attributes.remove("boards_editor_context")
    caller.msg("Board editor closed.")


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


class CmdBoard(StrictSwitchMixin, MuxCommand):
    """
    Read and manage bulletin boards.

    Usage:
        +bb                         - List all boards
        +bb <board>                 - List a board's posts
        +bb <board>/<post>          - Read a specific post
        +bb/post <board>=<title>    - Create a new post (opens editor)
        +bb/reply <board>/<post>    - Reply to a post (opens editor)
        +bb/edit <board>/<post>     - Edit your own post (opens editor)
        +bb/subscribe <board>       - Subscribe to a board
        +bb/unsubscribe <board>     - Unsubscribe from a board
        +bb/archive <board>/<post>  - Archive a post (staff only)
        +bb/new                     - Read your next unread post on your subscribed boards
        +bb/catchup [<board>]       - Mark a board read, or all your subscribed boards

    Staff usage:
        +bb/create <name>=<description>  - Make an OOC board, last in the list
        +bb/name <board>=<name>          - Rename a board
        +bb/desc <board>=<description>   - Change or clear a board's description
        +bb/type <board>=<ic or ooc>     - Change a board's type
        +bb/order <board>=<position>     - Move a board to that number in +bb
        +bb/readonly <board>=<on or off> - Choose whether only staff can post
        +bb/archive <board>              - Hide a board and close it to posts
        +bb/restore [<board>]            - List archived boards, or bring one back

    Boards can be referenced by number (1, 2, 3…) or by name.
    Post numbers are per-board (e.g. +bb General/1).

    The board list shows how many posts on each board you haven't read.
    Reading a post with +bb/new or +bb <board>/<post> marks that post read.
    Replies listed under it stay unread. Catching up marks everything now on
    a board read. Later posts stay unread. In-game and website reading share
    one read state. Matching Inbox activity resolves as its covered posts are
    read, but acknowledging an Inbox alert never changes the board read state.

    Subscribing turns on account alerts for new board activity.
    IC boards (marked [IC]) hold narrative posts that may earn XP.

    Changing a board's type also affects its posts from the past 7 days. If it
    has any, +bb/type shows how many and gives you a token to confirm with.

    Archiving a board also asks you to confirm with a token. The board and its
    posts leave the lists and notices, but still open by name and by link.
    """

    switch_options = (
        "post",
        "reply",
        "edit",
        "subscribe",
        "unsubscribe",
        "archive",
        "new",
        "catchup",
        "create",
        "name",
        "desc",
        "type",
        "order",
        "readonly",
        "restore",
    )

    key = "+bb"
    aliases = ["+board"]  # noqa: RUF012
    help_category = "Communication"
    locks = "cmd:all()"

    def func(self):
        caller = self.caller
        switches = [s.lower() for s in self.switches]

        if not switches:
            if not self.args:
                self._list_boards()
            elif "/" in self.args:
                board_arg, post_arg = self.args.split("/", 1)
                board, err = _lookup_board(board_arg.strip())
                if err:
                    caller.msg(err)
                    return
                post, err = _lookup_post(board, post_arg.strip())
                if err:
                    caller.msg(err)
                    return
                self._read_post(board, post)
            else:
                board, err = _lookup_board(self.args)
                if err:
                    caller.msg(err)
                    return
                self._read_board(board)
            return

        switch = switches[0]
        if switch in {"post", "reply", "edit"}:
            from evennia_links.communication import denial

            blocked = denial(caller, "board")
            if blocked:
                caller.msg(blocked)
                return
        dispatch = {
            "post": self._post,
            "reply": self._reply,
            "edit": self._edit,
            "subscribe": self._subscribe,
            "unsubscribe": self._unsubscribe,
            "archive": self._archive,
            "new": self._read_next,
            "catchup": self._catch_up,
            "create": self._create,
            "name": self._name,
            "desc": self._desc,
            "type": self._type,
            "order": self._order,
            "readonly": self._readonly,
            "restore": self._restore,
        }
        handler = dispatch.get(switch)
        if handler:
            handler()
        else:
            caller.msg(f"|rUnknown switch:|n /{switch}. See |whelp +bb|n for usage.")

    # -----------------------------------------------------------------------
    # Read operations
    # -----------------------------------------------------------------------

    def _list_boards(self):
        from evennia_boards.models import Board, Post, Subscription
        from evennia_boards.presentation import PolicyContext, read_marks, unread_posts

        caller = self.caller
        boards = list(Board.objects.all())
        if not boards:
            hint = " Add one with |w+bb/create <name>=<description>|n." if is_staff(caller) else ""
            caller.msg(f"No bulletin boards configured.{hint}")
            return

        account = _resolve_account(caller)
        sub_board_ids = set(
            Subscription.objects.filter(account=account).values_list("board_id", flat=True)
        )
        policy = PolicyContext(caller, staff=is_staff(caller))
        marks = read_marks(policy.account)
        counts = {}
        for board in boards:
            rows = list(
                Post.objects.filter(board=board).select_related(
                    "author", "board", "parent_post", "parent_post__author"
                )
            )
            projection = policy.project_many(rows, persist_hidden=False)
            visible = sum(value is not None for value in projection.values())
            unread = 0
            if policy.account is not None:
                # Same result as passing every row: the predicate re-applies the mark.
                above = [row for row in rows if row.post_number > marks.get(board.pk, 0)]
                unread = len(
                    unread_posts(caller, above, context=policy, persist_hidden=False, marks=marks)
                )
            counts[board.pk] = (visible, unread)
        policy.persist_hidden()

        def count_text(board):
            visible, unread = counts[board.pk]
            text = f"{visible} post{'s' if visible != 1 else ''}"
            return f"{text}, {unread} unread" if unread else text

        if uses_screenreader(caller):
            count = len(boards)
            lines = [f"Bulletin Boards: {count} board{'s' if count != 1 else ''}"]
            for idx, board in enumerate(boards, start=1):
                tags = []
                if board.pk in sub_board_ids:
                    tags.append("subscribed")
                if board.board_type == board.BoardType.IC:
                    tags.append("IC")
                if board.is_read_only:
                    tags.append("read-only")
                tag_str = f" ({', '.join(tags)})" if tags else ""
                desc = f": {board.description}" if board.description else ""
                lines.append(f"  {idx}. {board.name}{tag_str} — {count_text(board)}{desc}")
            caller.msg("\n".join(lines))
            return

        lines = ["|wBulletin Boards|n", "-" * 60]
        for idx, board in enumerate(boards, start=1):
            sub_tag = "|g[sub]|n " if board.pk in sub_board_ids else "      "
            type_tag = " |c[IC]|n" if board.board_type == board.BoardType.IC else ""
            ro_tag = " |y[read-only]|n" if board.is_read_only else ""
            lines.append(
                f"  {idx:2}. {sub_tag}|w{board.name}|n{type_tag}{ro_tag} — {count_text(board)}"
            )
            if board.description:
                lines.append(f"        {board.description}")
        lines.append("-" * 60)
        lines.append(
            "Use |w+bb <board>|n to list a board's posts, |w+bb/subscribe <board>|n to subscribe."
        )
        lines.append("Use |w+bb/new|n to read your next unread post on your subscribed boards.")
        caller.msg("\n".join(lines))

    def _archived_tag(self, board):
        """Mark an archived board beside its name."""
        if not board.is_archived:
            return ""
        return " (archived)" if uses_screenreader(self.caller) else " |y[archived]|n"

    def _read_board(self, board):
        from evennia_boards.models import Post
        from evennia_boards.presentation import PolicyContext

        caller = self.caller
        rows = list(
            Post.objects.filter(board=board)
            .select_related("author", "board", "parent_post", "parent_post__author")
            .order_by("post_number")
        )
        policy = PolicyContext(caller, staff=is_staff(caller))
        projected = policy.project_many(rows)
        posts = [projected[row.pk] for row in rows if projected[row.pk] is not None]
        type_tag = " |c[IC]|n" if board.board_type == board.BoardType.IC else ""
        archived_tag = self._archived_tag(board)

        if uses_screenreader(caller):
            sr_type = " (IC)" if board.board_type == board.BoardType.IC else ""
            lines = [f"Board: {board.name}{sr_type}{archived_tag}"]
            if board.description:
                lines.append(f"  {board.description}")
            if not posts:
                lines.append("  No posts yet.")
            else:
                for post in posts:
                    if post.parent_post and post.parent_post.is_suppressed:
                        reply_str = f" ({post.parent_post_label})"
                    elif post.parent_post:
                        reply_str = f" (reply to #{post.parent_post.post_number})"
                    else:
                        reply_str = ""
                    author = "" if post.is_placeholder else f" — by {post.author_name}"
                    lines.append(
                        f"  Post {post.post_number}: {post.title}{reply_str}{author}"
                        f" ({post.created_at.strftime('%Y-%m-%d')})"
                    )
            caller.msg("\n".join(lines))
            policy.commit_placeholders(post.pk for post in posts if post.is_placeholder)
            return

        lines = [f"|wBoard: {board.name}|n{type_tag}{archived_tag}"]
        if board.description:
            lines.append(f"  {board.description}")
        lines.append("-" * 60)
        if not posts:
            lines.append("  No posts yet.")
        else:
            for post in posts:
                if post.parent_post and post.parent_post.is_suppressed:
                    reply_tag = f"  {post.parent_post_label} "
                else:
                    reply_tag = "  Re: " if post.parent_post_id else ""
                author = "" if post.is_placeholder else f" — {post.author_name}"
                lines.append(
                    f"  {post.post_number:3}. {reply_tag}|w{post.title}|n{author}"
                    f" ({post.created_at.strftime('%Y-%m-%d')})"
                )
        lines.append("-" * 60)
        lines.append(f"Use |w+bb {board.name}/<number>|n to read a post.")
        caller.msg("\n".join(lines))
        policy.commit_placeholders(post.pk for post in posts if post.is_placeholder)

    def _read_post(self, board, post, *, quiet_missing=False):
        """Show one post with its reply list and record what was read.

        Returns:
            bool: True when something was displayed.
        """
        from evennia_boards.models import Post
        from evennia_boards.presentation import HIDDEN_PARENT_LABEL, PolicyContext

        caller = self.caller
        try:
            root = Post.objects.select_related(
                "author", "board", "parent_post", "parent_post__author"
            ).get(pk=post.pk)
        except Post.DoesNotExist:
            # Archived or deleted after it was chosen.
            if not quiet_missing:
                caller.msg("That post is no longer available.")
            return False
        policy = PolicyContext(caller, staff=is_staff(caller))
        thread = policy.open_thread(root)
        root_view, reply_views = thread.root, thread.replies
        if not thread.found:
            if not quiet_missing:
                caller.msg(f"No post #{root.post_number} on {board.name}.")
            return False
        if root_view is None:
            lines = [HIDDEN_PARENT_LABEL]
            for reply in reply_views:
                author = "" if reply.is_placeholder else f" — {reply.author_name}"
                lines.append(
                    f"  #{reply.post_number} {reply.title}{author}"
                    f" ({reply.created_at.strftime('%Y-%m-%d')})"
                )
            caller.msg("\n".join(lines))
            # A hidden root opens nothing. Only shown placeholder replies count as read.
            policy.commit_thread(thread)
            return True

        lines = [
            f"|wPost #{root_view.post_number} — {root_view.title}|n",
            f"  |wBoard:|n  {board.name}{self._archived_tag(board)}",
            f"  |wDate:|n   {root_view.created_at.strftime('%Y-%m-%d %H:%M')} UTC",
        ]
        if not root_view.is_placeholder:
            lines.insert(2, f"  |wAuthor:|n {root_view.author_name}")
        if root_view.parent_post and root_view.parent_post.is_suppressed:
            lines.append(f"  |wReply to:|n {root_view.parent_post_label}")
        elif root_view.parent_post:
            lines.append(
                f"  |wReply to:|n #{root_view.parent_post.post_number} — "
                f"{root_view.parent_post.title}"
            )
        lines.append("-" * 60)
        if not root_view.is_placeholder:
            lines.append(root_view.content)
        lines.append("-" * 60)
        if reply_views:
            lines.append("|wReplies:|n")
            for reply in reply_views:
                author = "" if reply.is_placeholder else f" — {reply.author_name}"
                lines.append(
                    f"  #{reply.post_number} |w{reply.title}|n{author}"
                    f" ({reply.created_at.strftime('%Y-%m-%d')})"
                )
        caller.msg("\n".join(lines))
        # Only the root is opened. Replies listed under it stay unread unless
        # they were shown as placeholders.
        policy.commit_thread(thread)
        return True

    def _reading_account(self):
        from evennia_boards.presentation import account_for

        account = account_for(self.caller)
        if account is None:
            self.caller.msg("Reading needs an account.")
        return account

    def _unread_on(self, policy, boards):
        """Yield ``(board, unread rows)`` for each board, in order."""
        from evennia_boards.presentation import read_marks, unread_on_board

        marks = read_marks(policy.account, [board.pk for board in boards])
        for board in boards:
            yield board, unread_on_board(policy, board.pk, marks=marks)

    def _read_next(self):
        from evennia_boards.models import Board
        from evennia_boards.presentation import PolicyContext

        caller = self.caller
        if self.args.strip():
            caller.msg("Usage: |w+bb/new|n")
            return
        account = self._reading_account()
        if account is None:
            return
        boards = list(Board.objects.filter(subscriptions__account=account))
        if not boards:
            caller.msg("You aren't subscribed to any boards. Use |w+bb/subscribe <board>|n first.")
            return
        policy = PolicyContext(caller, staff=is_staff(caller), account=account)
        target = next(
            ((board, rows[0]) for board, rows in self._unread_on(policy, boards) if rows), None
        )
        if target is None:
            caller.msg("You have no unread posts on your subscribed boards.")
            return
        if not self._read_post(*target, quiet_missing=True):
            caller.msg("That post is no longer available. Use |w+bb/new|n again.")
            return
        policy = PolicyContext(caller, staff=is_staff(caller), account=account)
        remaining = sum(len(rows) for _, rows in self._unread_on(policy, boards))
        if remaining:
            verb = "remain" if remaining != 1 else "remains"
            caller.msg(
                f"{remaining} unread post{'s' if remaining != 1 else ''} {verb} "
                "on your subscribed boards."
            )
        else:
            caller.msg("That was your last unread post on your subscribed boards.")

    def _catch_up(self):
        from evennia_boards.models import Board
        from evennia_boards.presentation import catch_up

        caller = self.caller
        account = self._reading_account()
        if account is None:
            return
        if self.args.strip():
            board = self._open_board(self.args)
            if not board:
                return
            catch_up(account, [board.pk])
            caller.msg(f"Marked {board.name} read.")
            return
        boards = list(Board.objects.filter(subscriptions__account=account))
        if not boards:
            caller.msg(
                "You aren't subscribed to any boards. "
                "Use |w+bb/catchup <board>|n to mark one board read."
            )
            return
        catch_up(account, [board.pk for board in boards])
        count = len(boards)
        caller.msg(f"Marked {count} subscribed board{'s' if count != 1 else ''} read.")

    def _open_board(self, arg):
        """Return the board to act on, or None after saying it's unknown or archived."""
        board, err = _lookup_board(arg)
        if board and board.is_archived:
            board, err = None, _archived_text(self.caller, board)
        if err:
            self.caller.msg(err)
        return board

    # -----------------------------------------------------------------------
    # Write operations (require Character puppet)
    # -----------------------------------------------------------------------

    def _post(self):
        caller = self.caller
        if not _requires_character(caller):
            caller.msg("You must be playing as a character to post.")
            return
        if not self.lhs or not self.rhs:
            caller.msg("Usage: |w+bb/post <board>=<title>|n")
            return
        board = self._open_board(self.lhs)
        if not board:
            return
        if _closed_to(caller, board):
            caller.msg(f"|r{board.name} is read-only.|n Staff only.")
            return
        title = self.rhs.strip()
        if not title:
            caller.msg("Usage: |w+bb/post <board>=<title>|n")
            return
        if caller.attributes.get("boards_editor_context"):
            caller.msg(
                "You already have a board editor open. "
                "Finish or close it first (|w:wq|n to save, |w:q|n to quit)."
            )
            return
        caller.attributes.add(
            "boards_editor_context", {"mode": "post", "board_pk": board.pk, "title": title}
        )
        EvEditor(
            caller,
            loadfunc=_bb_load,
            savefunc=_bb_save,
            quitfunc=_bb_quit,
            key="bb_post_editor",
            persistent=True,
        )

    def _reply(self):
        caller = self.caller
        if not _requires_character(caller):
            caller.msg("You must be playing as a character to post.")
            return
        if not self.args or "/" not in self.args:
            caller.msg("Usage: |w+bb/reply <board>/<post#>|n")
            return
        board_arg, post_arg = self.args.split("/", 1)
        board = self._open_board(board_arg)
        if not board:
            return
        if _closed_to(caller, board):
            caller.msg(f"|r{board.name} is read-only.|n Staff only.")
            return
        post, err = _lookup_post(board, post_arg.strip())
        if err:
            caller.msg(err)
            return
        if caller.attributes.get("boards_editor_context"):
            caller.msg(
                "You already have a board editor open. "
                "Finish or close it first (|w:wq|n to save, |w:q|n to quit)."
            )
            return
        caller.attributes.add(
            "boards_editor_context",
            {
                "mode": "reply",
                "board_pk": board.pk,
                "parent_post_pk": post.pk,
            },
        )
        EvEditor(
            caller,
            loadfunc=_bb_load,
            savefunc=_bb_save,
            quitfunc=_bb_quit,
            key="bb_reply_editor",
            persistent=True,
        )

    def _edit(self):
        caller = self.caller
        if not _requires_character(caller):
            caller.msg("You must be playing as a character to edit posts.")
            return
        if not self.args or "/" not in self.args:
            caller.msg("Usage: |w+bb/edit <board>/<post#>|n")
            return
        board_arg, post_arg = self.args.split("/", 1)
        board = self._open_board(board_arg)
        if not board:
            return
        post, err = _lookup_post(board, post_arg.strip())
        if err:
            caller.msg(err)
            return
        if post.author != caller and not is_staff(caller):
            caller.msg("|rYou can only edit your own posts.|n")
            return
        if caller.attributes.get("boards_editor_context"):
            caller.msg(
                "You already have a board editor open. "
                "Finish or close it first (|w:wq|n to save, |w:q|n to quit)."
            )
            return
        caller.attributes.add("boards_editor_context", {"mode": "edit", "post_pk": post.pk})
        EvEditor(
            caller,
            loadfunc=_bb_load,
            savefunc=_bb_save,
            quitfunc=_bb_quit,
            key="bb_edit_editor",
            persistent=True,
        )

    # -----------------------------------------------------------------------
    # Subscription management
    # -----------------------------------------------------------------------

    def _subscribe(self):
        caller = self.caller
        if not self.args:
            caller.msg("Usage: |w+bb/subscribe <board>|n")
            return
        board = self._open_board(self.args)
        if not board:
            return
        from evennia_boards.models import BoardArchived, Subscription

        account = _resolve_account(caller)
        try:
            _, created = Subscription.objects.get_or_create(account=account, board=board)
        except BoardArchived:
            caller.msg(_archived_text(caller, board))
            return
        if created:
            caller.msg(f"|gSubscribed to {board.name}.|n Boards will alert you to new activity.")
        else:
            caller.msg(f"You are already subscribed to {board.name}.")

    def _unsubscribe(self):
        caller = self.caller
        if not self.args:
            caller.msg("Usage: |w+bb/unsubscribe <board>|n")
            return
        board, err = _lookup_board(self.args)
        if err:
            caller.msg(err)
            return
        account = _resolve_account(caller)
        from evennia_boards.subscriptions import unsubscribe

        deleted = unsubscribe(account, board)
        if deleted:
            caller.msg(f"|yUnsubscribed from {board.name}.|n")
        else:
            caller.msg(f"You are not subscribed to {board.name}.")

    # -----------------------------------------------------------------------
    # Staff operations
    # -----------------------------------------------------------------------

    def _archive(self):
        caller = self.caller
        if not is_staff(caller):
            caller.msg("|rOnly staff can archive posts or boards.|n")
            return
        if not self.lhs:
            caller.msg("Usage: |w+bb/archive <board>|n or |w+bb/archive <board>/<post#>|n")
        elif "/" in self.args:
            self._archive_post()
        else:
            self._archive_board()

    def _archive_post(self):
        caller = self.caller
        board_arg, post_arg = self.args.split("/", 1)
        board, err = _lookup_board(board_arg.strip())
        if err:
            caller.msg(err)
            return
        post, err = _lookup_post(board, post_arg.strip())
        if err:
            caller.msg(err)
            return
        post.archive(editor=caller)
        caller.msg(f"|yPost #{post.post_number} on {board.name} archived.|n")

    def _archive_board(self):
        """Preview archiving a board, or do it when the token confirms it."""
        from evennia_boards.services import (
            BoardError,
            archive_board,
            archive_text,
            archive_token,
            check_archive_token,
        )

        caller = self.caller
        board, err = _lookup_board(self.lhs)
        if err:
            caller.msg(err)
            return
        account_id = getattr(_resolve_account(caller), "pk", None)
        if self.rhs:
            try:
                # First, because a number may name another board by now.
                check_archive_token(board, account_id, self.rhs)
                archive_board(board, caller)
            except BoardError as error:
                caller.msg(str(error))
                return
            caller.msg(f"Archived {board.name}. Bring it back with |w+bb/restore {board.name}|n.")
        elif board.is_archived:
            caller.msg(f"{board.name} is already archived.")
        else:
            token = archive_token(board, account_id)
            caller.msg(
                f"{archive_text(board)}\n"
                f"To archive one post instead: |w+bb/archive {board.name}/<post#>|n\n"
                f"Nothing has changed yet. To confirm: |w+bb/archive {self.lhs}={token}|n\n"
                "The token lasts 15 minutes."
            )

    def _restore(self):
        """List archived boards, or restore the one named by everything typed.

        A name from before the current checks may contain ``/`` or ``=`` or be
        only digits, so the argument is never split or read as a number.
        """
        from evennia_boards.models import Board
        from evennia_boards.services import BoardError, boards_named, restore_board

        caller = self.caller
        if not is_staff(caller):
            caller.msg("|rOnly staff can manage boards.|n")
            return
        arg = self.args.strip()
        archived = Board.all_objects.filter(is_archived=True).order_by("name")
        if not arg:
            if not archived:
                caller.msg("No archived boards.")
                return
            lines = ["Archived boards:"]
            lines += [
                f"  {board.name}, archived {board.archived_at:%Y-%m-%d} by {board.archived_by_name}"
                for board in archived
            ]
            lines.append("Bring one back with |w+bb/restore <board>|n.")
            caller.msg("\n".join(lines))
            return
        matches = boards_named(arg, archived)
        if len(matches) > 1:
            caller.msg(_many_archived(arg))
            return
        if not matches:
            in_use = boards_named(arg, Board.objects.all())
            caller.msg(
                f"{in_use[0].name} isn't archived."
                if in_use
                else f"No archived board named '{arg}'."
            )
            return
        try:
            board = restore_board(matches[0])
        except BoardError as error:
            caller.msg(str(error))
            return
        caller.msg(f"Restored {board.name} as board {board.order}.")

    def _can_manage(self, usage):
        """Return True if the caller may manage boards and gave a target and a value."""
        if not is_staff(self.caller):
            self.caller.msg("|rOnly staff can manage boards.|n")
            return False
        if not self.lhs or self.rhs is None:
            self.caller.msg(f"Usage: |w+bb/{usage}|n")
            return False
        return True

    def _board_to_manage(self, usage):
        """Return the board named before the ``=``, or None after saying why not."""
        return self._open_board(self.lhs) if self._can_manage(usage) else None

    def _update(self, board, field, value, **kwargs):
        """Save one value and return the BoardChange, or None after a refusal."""
        from evennia_boards.services import BoardError, update_board

        try:
            return update_board(board, {field: value}, **kwargs)
        except BoardError as error:
            self.caller.msg(str(error))
            return None

    def _create(self):
        from evennia_boards.services import BoardError, create_board

        if not self._can_manage("create <name>=<description>"):
            return
        try:
            board = create_board(self.lhs, self.rhs)
        except BoardError as error:
            self.caller.msg(str(error))
            return
        self.caller.msg(
            f"Created {board.name} as board {board.order}. It's an OOC board players can "
            "post on. Change that with |w+bb/type|n and |w+bb/readonly|n."
        )

    def _name(self):
        board = self._board_to_manage("name <board>=<name>")
        change = board and self._update(board, "name", self.rhs)
        if not change:
            return
        if change.changed:
            self.caller.msg(f"Renamed {board.name} to {change.board.name}.")
        else:
            self.caller.msg(f"{change.board.name} already has that name.")

    def _desc(self):
        board = self._board_to_manage("desc <board>=<description>")
        change = board and self._update(board, "description", self.rhs)
        if not change:
            return
        name = change.board.name
        if not change.changed:
            self.caller.msg(f"{name} already has that description.")
        elif change.board.description:
            self.caller.msg(f"Updated the description of {name}.")
        else:
            self.caller.msg(f"Cleared the description of {name}.")

    def _type(self):
        from evennia_boards.services import (
            BoardError,
            TypeChangeUnconfirmed,
            token_target,
            update_board,
        )

        caller = self.caller
        board = self._board_to_manage("type <board>=<ic or ooc>")
        if not board:
            return
        token = self.rhs if ":" in self.rhs else ""
        try:
            target = token_target(token) if token else self.rhs.lower()
            change = update_board(
                board,
                {"board_type": target},
                account_id=getattr(_resolve_account(caller), "pk", None),
                token=token,
            )
        except TypeChangeUnconfirmed as preview:
            lines = [
                str(preview),
                f"Nothing has changed yet. To confirm: |w+bb/type {self.lhs}={preview.token}|n",
                "The token lasts 15 minutes.",
            ]
            if preview.stale:
                lines.insert(0, "The number of recent posts changed, so nothing was changed.")
            caller.msg("\n".join(lines))
            return
        except BoardError as error:
            caller.msg(str(error))
            return
        now = "now" if change.changed else "already"
        caller.msg(
            f"{change.board.name} is {now} an {change.board.get_board_type_display()} board."
        )

    def _order(self):
        board = self._board_to_manage("order <board>=<position>")
        # The service refuses 0 and names the positions there are.
        position = _whole_number(self.rhs or "") or 0
        change = board and self._update(board, "position", position)
        if change:
            now = "now" if change.changed else "already"
            self.caller.msg(f"{change.board.name} is {now} board {position}.")

    def _readonly(self):
        board = self._board_to_manage("readonly <board>=<on or off>")
        if not board:
            return
        value = {"on": True, "off": False}.get(self.rhs.lower())
        if value is None:
            self.caller.msg("Choose on or off.")
            return
        change = self._update(board, "is_read_only", value)
        if not change:
            return
        name = change.board.name
        if value and change.changed:
            text = f"{name} is now read-only. Only staff can post on it."
        elif value:
            text = f"{name} is already read-only."
        else:
            now = "now" if change.changed else "already"
            text = f"Players can {now} post on {name}."
        self.caller.msg(text)
