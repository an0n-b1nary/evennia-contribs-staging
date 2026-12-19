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
and share one account-wide read state with the website.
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


def _lookup_board(arg):
    """Resolve a board by 1-indexed position or case-insensitive name.

    Returns:
        (Board, None) on success.
        (None, error_str) on failure.
    """
    from evennia_boards.models import Board

    arg = arg.strip()
    if arg.isdigit():
        idx = int(arg) - 1
        boards = list(Board.objects.all())
        if 0 <= idx < len(boards):
            return boards[idx], None
        return None, f"No board at position {arg}. Use |w+bb|n to list boards."
    try:
        return Board.objects.get(name__iexact=arg), None
    except Board.DoesNotExist:
        return None, f"No board named '{arg}'. Use |w+bb|n to list boards."
    except Board.MultipleObjectsReturned:
        return None, f"Multiple boards match '{arg}'. Be more specific."


def _lookup_post(board, arg):
    """Resolve a post by post_number on *board* (archived posts appear not found).

    Returns:
        (Post, None) on success.
        (None, error_str) on failure.
    """
    from evennia_boards.models import Post

    if not arg.isdigit():
        return (
            None,
            f"Post number must be an integer. Usage: |w+bb {board.name}/<number>|n",
        )
    post_num = int(arg)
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


def _bb_save(caller, buffer):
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
            board = Board.objects.get(pk=ctx["board_pk"])
        except Board.DoesNotExist:
            caller.msg("|rError: the board no longer exists.|n")
            return False
        Post.create_post(board=board, author=caller, title=ctx["title"], content=content)
        caller.msg(f"|gPost created on {board.name}.|n")
        return True

    elif mode == "reply":
        from evennia_boards.models import Board, Post
        from evennia_boards.presentation import PolicyContext

        try:
            board = Board.objects.get(pk=ctx["board_pk"])
            parent = Post.all_objects.get(pk=ctx["parent_post_pk"])
        except (Board.DoesNotExist, Post.DoesNotExist):
            caller.msg("|rError: the board or parent post no longer exists.|n")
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
        from evennia_boards.models import Post, PostVersion

        try:
            post = Post.all_objects.get(pk=ctx["post_pk"])
        except Post.DoesNotExist:
            caller.msg("|rError: the post no longer exists.|n")
            return False
        old_content = post.content
        if content == old_content.strip():
            caller.msg("No changes to save.")
            return True
        PostVersion.create_version(parent=post, content=old_content, editor=caller)
        post.content = content
        post.save(update_fields=["content", "updated_at"])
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
            caller.msg("No bulletin boards configured.")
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

        if uses_screenreader(caller):
            sr_type = " (IC)" if board.board_type == board.BoardType.IC else ""
            lines = [f"Board: {board.name}{sr_type}"]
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

        lines = [f"|wBoard: {board.name}|n{type_tag}"]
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
        replies = list(
            Post.objects.filter(parent_post=root)
            .select_related("author", "board", "parent_post", "parent_post__author")
            .order_by("post_number")
        )
        policy = PolicyContext(caller, staff=is_staff(caller))
        projected = policy.project_many([root, *replies])
        root_view = projected[root.pk]
        reply_views = [projected[row.pk] for row in replies if projected[row.pk] is not None]
        if root_view is None:
            if not reply_views:
                if not quiet_missing:
                    caller.msg(f"No post #{root.post_number} on {board.name}.")
                return False
            lines = [HIDDEN_PARENT_LABEL]
            for reply in reply_views:
                author = "" if reply.is_placeholder else f" — {reply.author_name}"
                lines.append(
                    f"  #{reply.post_number} {reply.title}{author}"
                    f" ({reply.created_at.strftime('%Y-%m-%d')})"
                )
            caller.msg("\n".join(lines))
            # A hidden root opens nothing. Only shown placeholder replies count as read.
            policy.commit_placeholders(reply.pk for reply in reply_views if reply.is_placeholder)
            return True

        lines = [
            f"|wPost #{root_view.post_number} — {root_view.title}|n",
            f"  |wBoard:|n  {board.name}",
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
        policy.commit_read(
            opened_ids=[] if root_view.is_placeholder else [root.pk],
            shown_ids=[row.pk for row in [root_view, *reply_views] if row.is_placeholder],
        )
        return True

    def _reading_account(self):
        from evennia_boards.presentation import account_for

        account = account_for(self.caller)
        if account is None:
            self.caller.msg("Reading needs an account.")
        return account

    def _unread_on(self, policy, boards):
        """Yield ``(board, unread rows)`` for each board, in order."""
        from evennia_boards.models import Post
        from evennia_boards.presentation import read_marks, unread_posts

        marks = read_marks(policy.account, [board.pk for board in boards])
        for board in boards:
            candidates = (
                Post.objects.filter(board=board, post_number__gt=marks.get(board.pk, 0))
                .select_related("author", "board", "parent_post", "parent_post__author")
                .order_by("post_number")
            )
            yield board, unread_posts(self.caller, candidates, context=policy, marks=marks)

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
            board, err = _lookup_board(self.args)
            if err:
                caller.msg(err)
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
        board, err = _lookup_board(self.lhs)
        if err:
            caller.msg(err)
            return
        if board.is_read_only and not is_staff(caller):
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
        board, err = _lookup_board(board_arg.strip())
        if err:
            caller.msg(err)
            return
        if board.is_read_only and not is_staff(caller):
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
        board, err = _lookup_board(board_arg.strip())
        if err:
            caller.msg(err)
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
        board, err = _lookup_board(self.args)
        if err:
            caller.msg(err)
            return
        from evennia_boards.models import Subscription

        account = _resolve_account(caller)
        _, created = Subscription.objects.get_or_create(account=account, board=board)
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
            caller.msg("|rOnly staff can archive posts.|n")
            return
        if not self.args or "/" not in self.args:
            caller.msg("Usage: |w+bb/archive <board>/<post#>|n")
            return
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
