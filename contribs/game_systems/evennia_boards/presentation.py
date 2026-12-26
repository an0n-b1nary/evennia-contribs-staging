# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Viewer-scoped, immutable board projections and the account read state.

This module is the only player-facing adapter between raw ``Post`` rows and
their display values. A context caches a sender's Links policy once for the
request or command, and its frozen projections never retain a raw Post object.

It also owns the read state. A post is unread for an account when it is
active, visible under the reader's current policy, above the account's
``BoardReadMark`` for its board, and has no ``PostReadReceipt`` for the
account. ``unread_posts`` is the one predicate every Boards unread count and
``+bb/new`` use, and ``unread_on_board`` applies it to one board for the
website's board page, post page, next-unread link and Mark board read
button. Marks and receipts affect unread state only; they never change
presentation.

Only ``catch_up`` raises a ``BoardReadMark``. Page views and post reads
record receipts only.
"""

from dataclasses import dataclass

from django.apps import apps
from django.db import transaction
from django.db.models import F, Max
from evennia.accounts.models import AccountDB

from evennia_links.ignoring import ignore_mode

PLACEHOLDER_TITLE = "[A post by an ignored player.]"
HIDDEN_PARENT_LABEL = "[reply to a hidden post]"


def account_for(viewer):
    """Resolve the account without requiring Social or a selected character."""
    if isinstance(viewer, AccountDB):
        return viewer
    if not viewer:
        return None
    return getattr(viewer, "account", None) or getattr(getattr(viewer, "db", None), "account", None)


def web_viewer(request):
    """Use the selected web character, or the account when none is selected."""
    from evennia_links.characters import web_character

    return web_character(request.user) or request.user


def web_policy(request, *, staff):
    """Build a website PolicyContext whose read state is the logged-in account.

    Ignore policy follows the selected web character, which may be a roster
    character nobody is puppeting. Read state always follows ``request.user``
    so website counts match in-game reading whether or not the player is
    connected.
    """
    user = request.user
    account = user if getattr(user, "is_authenticated", False) else None
    return PolicyContext(web_viewer(request), staff=staff, account=account)


def _lock_account(account):
    """Serialize read-state writers for one account, SQLite included."""
    accounts = AccountDB.objects
    # The no-op write takes SQLite's write lock before any read in this transaction.
    accounts.filter(pk=account.pk).update(last_login=F("last_login"))
    locked = accounts.select_for_update().get(pk=account.pk)
    locked.attributes.reset_cache()
    return locked


def _lock_notice_recipients(account, *, using=None, create_account_owner=False):
    """Prelock the account's full retained Inbox owner set when N is available."""
    if not account or not getattr(account, "pk", None) or not apps.is_installed("evennia_notices"):
        return False
    try:
        from evennia_notices.board_activity import reconcile_legacy_account, storage_ready
    except (ImportError, LookupError):
        return False
    using = using or account._state.db or "default"
    if not storage_ready(using):
        return False
    reconcile_legacy_account(account, using=using, for_routing=create_account_owner)
    return True


def read_marks(account, board_ids=None):
    """Return ``{board_id: post_number}`` read marks for an account."""
    if not account or not getattr(account, "pk", None):
        return {}
    from evennia_boards.models import BoardReadMark

    marks = BoardReadMark.objects.filter(account_id=account.pk)
    if board_ids is not None:
        marks = marks.filter(board_id__in=list(board_ids))
    return dict(marks.values_list("board_id", "post_number"))


def _raise_marks(account_id, marks):
    """Raise board marks, never lowering one; unknown boards are skipped.

    Only ``catch_up`` calls this.
    """
    from evennia_boards.models import Board, BoardReadMark

    wanted = {}
    for board_id, number in marks.items():
        if board_id is None or number is None or int(number) <= 0:
            continue
        wanted[int(board_id)] = int(number)
    if not wanted:
        return
    for board_id in Board.objects.filter(pk__in=wanted).values_list("pk", flat=True):
        number = wanted[board_id]
        BoardReadMark.objects.bulk_create(
            [BoardReadMark(account_id=account_id, board_id=board_id, post_number=0)],
            ignore_conflicts=True,
        )
        BoardReadMark.objects.filter(
            account_id=account_id, board_id=board_id, post_number__lt=number
        ).update(post_number=number)


def _resolve_notice_activity(
    account,
    *,
    post_ids=(),
    board_ids=(),
    using=None,
    reconcile=True,
    recipients_locked=False,
):
    """Resolve only claimed alert posts B's shared read predicate considers read."""
    if not account or not account.pk or not apps.is_installed("evennia_notices"):
        return 0
    try:
        from evennia_notices.board_activity import (
            activity_post_ids,
            lock_account_recipients,
            reconcile_legacy_account,
            resolve_read,
            storage_ready,
        )
    except (ImportError, LookupError):
        # B 0.6.6 can be installed beside a prior Notices wheel during an
        # upgrade rollback. Keep its legacy read path available until the
        # account-scoped activity module is restored.
        return 0

    using = using or account._state.db or "default"
    if not storage_ready(using):
        return 0
    if reconcile and not recipients_locked:
        reconcile_legacy_account(account, using=using)
        recipients_locked = True
    elif recipients_locked:
        # A recipient lock set was established by the outer read/write
        # operation. Reconciliation after that point could discover an older
        # owner and acquire it out of order.
        reconcile = False
    if not recipients_locked:
        lock_account_recipients(account, using=using)
    candidates = activity_post_ids(account.pk, board_ids=board_ids, post_ids=post_ids, using=using)
    if not candidates:
        return 0
    from evennia_boards.models import Post, PostReadReceipt

    rows = list(
        Post.objects.using(using)
        .filter(pk__in=candidates)
        .order_by("pk")
        .values_list("pk", "board_id", "post_number", "author_id", "created_at")
    )
    if not rows:
        return 0
    context = PolicyContext(account)
    unread = unread_post_metadata(
        account,
        [row[:4] for row in rows],
        context=context,
        persist_hidden=False,
        account_locked=True,
    )
    unread_ids = {row[0] for row in unread}
    hidden_ids = set(context.hidden_ids).intersection(candidates)
    if hidden_ids:
        PostReadReceipt.objects.using(using).bulk_create(
            [
                PostReadReceipt(
                    account_id=account.pk,
                    post_id=post_id,
                    reason=PostReadReceipt.Reason.IGNORED,
                )
                for post_id in hidden_ids
            ],
            ignore_conflicts=True,
        )
        PostReadReceipt.objects.using(using).filter(
            account_id=account.pk,
            post_id__in=hidden_ids,
            reason=PostReadReceipt.Reason.OPENED,
        ).update(reason=PostReadReceipt.Reason.IGNORED)
    resolved = [row for row in rows if row[0] not in unread_ids]
    if not resolved:
        return 0
    count = resolve_read(
        account,
        [(row[0], row[4]) for row in resolved],
        using=using,
        recipients_locked=True,
    )
    from evennia_boards.models import (
        Subscription,
        SubscriptionPostHandling,
        subscription_post_handling_ready,
    )

    boards = {row[1] for row in resolved}
    subscriptions = list(
        Subscription.objects.using(using)
        .filter(account_id=account.pk, board_id__in=boards)
        .values_list("pk", "board_id")
    )
    ids_by_board = {}
    for row in resolved:
        ids_by_board.setdefault(row[1], []).append(row)
    if subscription_post_handling_ready(using):
        SubscriptionPostHandling.objects.using(using).bulk_create(
            [
                SubscriptionPostHandling(
                    subscription_id=subscription_id,
                    post_id=row[0],
                    post_created_at=row[4],
                    reason=SubscriptionPostHandling.Reason.READ,
                )
                for subscription_id, board_id in subscriptions
                for row in ids_by_board.get(board_id, ())
            ],
            ignore_conflicts=True,
        )
    return count


def _save_receipts(
    account,
    post_ids,
    *,
    reason=None,
    account_locked=False,
    recipients_locked=False,
):
    """Persist read receipts and resolve matching Inbox activity.

    ``ignored`` receipts upgrade an existing ``opened`` row. ``opened``
    receipts never touch an existing row and are only written for posts above
    the board's current mark. Resolution uses the same shared unread predicate.
    """
    ids = set(post_ids)
    if not account or not account.pk or not ids:
        return

    from evennia_boards.models import Post, PostReadReceipt

    reason = reason or PostReadReceipt.Reason.IGNORED

    def save():
        if not recipients_locked:
            _lock_notice_recipients(account)
        posts = list(
            Post.all_objects.filter(pk__in=ids).values_list("pk", "board_id", "post_number")
        )
        resolution_ids = {post_id for post_id, _, _ in posts}
        if reason == PostReadReceipt.Reason.OPENED:
            marks = read_marks(account, {board_id for _, board_id, _ in posts})
            posts = [row for row in posts if row[2] > marks.get(row[1], 0)]
        existing_ids = {post_id for post_id, _, _ in posts}
        if existing_ids:
            PostReadReceipt.objects.bulk_create(
                [
                    PostReadReceipt(account_id=account.pk, post_id=post_id, reason=reason)
                    for post_id in existing_ids
                ],
                ignore_conflicts=True,
            )
            if reason == PostReadReceipt.Reason.IGNORED:
                PostReadReceipt.objects.filter(
                    account_id=account.pk,
                    post_id__in=existing_ids,
                    reason=PostReadReceipt.Reason.OPENED,
                ).update(reason=PostReadReceipt.Reason.IGNORED)
        _resolve_notice_activity(
            account,
            post_ids=resolution_ids,
            reconcile=False,
            recipients_locked=True,
        )

    if account_locked:
        save()
        return

    with transaction.atomic():
        _lock_account(account)
        save()


def record_authored(account_id, post_id, using):
    """Record an author's own new post as read, inside the post's transaction.

    This takes no account lock and checks no mark: a new post is numbered
    above every existing post, and an insert that ignores conflicts never
    downgrades an ``ignored`` receipt.
    """
    from evennia_boards.models import PostReadReceipt

    PostReadReceipt.objects.using(using).bulk_create(
        [
            PostReadReceipt(
                account_id=account_id, post_id=post_id, reason=PostReadReceipt.Reason.OPENED
            )
        ],
        ignore_conflicts=True,
    )


def commit_rendered_state(account, *, placeholder_ids=(), opened_ids=()):
    """Merge rendered placeholder receipts and opened posts under one account lock.

    Never moves a board mark.
    """
    if not account or not account.pk:
        return
    placeholders = set(placeholder_ids)
    opened = set(opened_ids) - placeholders
    if not placeholders and not opened:
        # Nothing to write: don't take the account write lock for a plain page view.
        return
    from evennia_boards.models import PostReadReceipt

    with transaction.atomic():
        locked_account = _lock_account(account)
        _lock_notice_recipients(locked_account)
        _save_receipts(
            locked_account,
            placeholders,
            account_locked=True,
            recipients_locked=True,
        )
        _save_receipts(
            locked_account,
            opened,
            reason=PostReadReceipt.Reason.OPENED,
            account_locked=True,
            recipients_locked=True,
        )


def catch_up(account, board_ids):
    """Raise each board's mark to its newest active post.

    Returns ``{board_id: newest active post_number}`` for boards with active
    posts. A value can be below the stored mark, which is never lowered.

    Boards with no active posts are left alone. Receipts are kept and
    subscription checkpoints are not changed. Covered Inbox activity resolves
    from the same account-wide read state.
    """
    ids = list(board_ids)
    if not account or not account.pk or not ids:
        return {}
    from evennia_boards.models import Post

    with transaction.atomic():
        locked_account = _lock_account(account)
        _lock_notice_recipients(locked_account)
        tops = dict(
            Post.objects.filter(board_id__in=ids)
            .order_by()
            .values("board_id")
            .annotate(top=Max("post_number"))
            .values_list("board_id", "top")
        )
        _raise_marks(locked_account.pk, tops)
        _resolve_notice_activity(
            locked_account,
            board_ids=ids,
            reconcile=False,
            recipients_locked=True,
        )
    return tops


@dataclass(frozen=True)
class BoardReference:
    """Safe board fields used by a displayed post reference."""

    pk: int
    name: str


@dataclass(frozen=True)
class ParentPresentation:
    """A parent reference with no access to the underlying Post instance."""

    pk: int
    post_number: int
    title: str
    author_name: str
    is_suppressed: bool = False


@dataclass(frozen=True)
class PostPresentation:
    """Immutable, safe subset of a post suitable for player-facing output."""

    pk: int
    board_id: int
    board: BoardReference
    post_number: int
    title: str
    content: str
    author_name: str
    author_id: int | None
    created_at: object
    updated_at: object
    parent_post_id: int | None
    parent_post: ParentPresentation | None
    parent_post_label: str | None
    is_placeholder: bool


_POST_RELATIONS = ("author", "board", "parent_post", "parent_post__author")


@dataclass(frozen=True)
class PostThread:
    """One post as ``+bb <board>/<post>`` and the website's post page show it.

    ``root`` is None when the root is hidden from this viewer. ``replies``
    holds the visible replies in ``post_number`` order.
    """

    root: PostPresentation | None
    replies: tuple[PostPresentation, ...]

    @property
    def found(self):
        """True when there is anything to show."""
        return self.root is not None or bool(self.replies)

    @property
    def opened_ids(self):
        """The root, unless it is hidden or shown as a placeholder."""
        if self.root is None or self.root.is_placeholder:
            return ()
        return (self.root.pk,)

    @property
    def placeholder_ids(self):
        """Every placeholder this thread shows, root or reply."""
        shown = (self.root, *self.replies)
        return tuple(post.pk for post in shown if post is not None and post.is_placeholder)


class PolicyContext:
    """One presentation-policy cache for one request or command evaluation."""

    def __init__(self, viewer, *, staff=None, account=None):
        self.viewer = viewer
        self.account = account if account is not None else account_for(viewer)
        if staff is None:
            from evennia_boards.commands import is_staff

            staff = is_staff(viewer)
        self.staff = bool(staff)
        self._modes = {}
        self.hidden_ids = set()
        self.placeholder_ids = set()
        self.serialized_placeholder_ids = set()

    def mode_for(self, sender):
        """Evaluate Links once for this distinct sender in this context."""
        if self.staff or sender is None:
            return None
        key = getattr(sender, "pk", None)
        if key is None:
            key = id(sender)
        if key not in self._modes:
            self._modes[key] = ignore_mode(self.viewer, sender, "boards")
        return self._modes[key]

    def project_many(self, posts, *, persist_hidden=True):
        """Map raw posts to immutable projections; hidden posts map to None."""
        projected = {}
        for post in posts:
            mode = self.mode_for(post.author)
            if mode == "hide":
                self.hidden_ids.add(post.pk)
                projected[post.pk] = None
                continue

            parent, parent_label, title = self._parent_projection(post)
            is_placeholder = mode == "placeholder"
            if is_placeholder:
                self.placeholder_ids.add(post.pk)
            projected[post.pk] = PostPresentation(
                pk=post.pk,
                board_id=post.board_id,
                board=BoardReference(post.board_id, post.board.name),
                post_number=post.post_number,
                title=PLACEHOLDER_TITLE if is_placeholder else title,
                content="" if is_placeholder else post.content,
                author_name="" if is_placeholder else post.author_name,
                author_id=None if is_placeholder else post.author_id,
                created_at=post.created_at,
                updated_at=post.updated_at,
                parent_post_id=post.parent_post_id,
                parent_post=parent,
                parent_post_label=parent_label,
                is_placeholder=is_placeholder,
            )
        if persist_hidden:
            self.persist_hidden()
        return projected

    def _parent_projection(self, post):
        title = self._safe_title(post)
        if not post.parent_post_id:
            return None, None, title
        raw_parent = post.parent_post
        if raw_parent is None:
            return None, None, title
        mode = self.mode_for(raw_parent.author)
        suppressed = mode in ("placeholder", "hide")
        if mode == "hide":
            self.hidden_ids.add(raw_parent.pk)
        parent = ParentPresentation(
            pk=raw_parent.pk,
            post_number=raw_parent.post_number,
            title=HIDDEN_PARENT_LABEL if suppressed else self._safe_title(raw_parent),
            author_name="" if suppressed else raw_parent.author_name,
            is_suppressed=suppressed,
        )
        return parent, HIDDEN_PARENT_LABEL if suppressed else None, title

    def _safe_title(self, post, visited=None):
        """Remove inherited titles through filtered ancestry without recursion."""
        visited = set() if visited is None else visited
        inherited_depth = 0
        current = post
        while True:
            if current.pk in visited:
                safe_title = f"post #{current.post_number}"
                break
            visited.add(current.pk)
            if not current.parent_post_id:
                safe_title = current.title
                break
            parent = current.parent_post
            if parent is None or current.title != f"Re: {parent.title}":
                safe_title = current.title
                break
            parent_mode = self.mode_for(parent.author)
            if parent_mode in ("placeholder", "hide"):
                safe_title = f"post #{parent.post_number}"
                inherited_depth += 1
                break
            inherited_depth += 1
            current = parent
        return "Re: " * inherited_depth + safe_title

    def project(self, post):
        """Project one Post while applying any current hide receipt."""
        return self.project_many([post]).get(post.pk)

    def persist_hidden(self, *, account_locked=False, recipients_locked=False):
        """Persist evaluated hides, never fail-open outcomes or placeholders."""
        if self.hidden_ids and self.account:
            _save_receipts(
                self.account,
                self.hidden_ids,
                account_locked=account_locked,
                recipients_locked=recipients_locked,
            )
            self.hidden_ids.clear()

    def commit_placeholders(self, post_ids):
        """Persist only placeholder ids known to this context and actually shown."""
        ids = set(post_ids).intersection(self.placeholder_ids)
        _save_receipts(self.account, ids)

    def open_thread(self, root):
        """Project one active post and its active replies for a single-post read.

        ``root`` must be a fresh ``Post.objects`` row. Hide receipts are
        persisted as for any projection; nothing is marked read until
        ``commit_thread``.
        """
        from evennia_boards.models import Post

        replies = list(
            Post.objects.filter(parent_post=root)
            .select_related(*_POST_RELATIONS)
            .order_by("post_number")
        )
        projected = self.project_many([root, *replies])
        return PostThread(
            root=projected[root.pk],
            replies=tuple(projected[row.pk] for row in replies if projected[row.pk] is not None),
        )

    def commit_thread(self, thread):
        """Record a shown thread: the root is opened, shown placeholders are read.

        Replies listed under the root stay unread unless they were shown as
        placeholders. A hidden root opens nothing.
        """
        commit_rendered_state(
            self.account,
            placeholder_ids=thread.placeholder_ids,
            opened_ids=thread.opened_ids,
        )


def visible_post_count(viewer, posts, *, context=None):
    """Count active/raw candidate rows after current hide policy projection."""
    context = context or PolicyContext(viewer)
    projection = context.project_many(list(posts))
    return sum(value is not None for value in projection.values())


def unread_posts(
    viewer,
    posts,
    *,
    context=None,
    placeholder_ids=(),
    persist_hidden=True,
    account_locked=False,
    recipients_locked=False,
    marks=None,
):
    """Return the unread candidate rows, in input order.

    This is the single unread predicate. A row is unread when its projection
    is visible under current policy, its ``post_number`` is above the
    account's mark for its board, the account has no receipt for it, and it
    is not in ``placeholder_ids`` (placeholders the caller will show now).
    Without an account only the policy applies. Pass ``marks`` to reuse one
    ``read_marks`` lookup across calls.
    """
    rows = list(posts)
    if not rows:
        return []
    context = context or PolicyContext(viewer)
    projection = context.project_many(rows, persist_hidden=False)
    if persist_hidden:
        context.persist_hidden(
            account_locked=account_locked,
            recipients_locked=recipients_locked,
        )
    account = context.account
    visible_ids = {post_id for post_id, value in projection.items() if value is not None}
    unread_ids = _unread_ids(
        [(row.pk, row.board_id, row.post_number) for row in rows],
        account,
        visible_ids,
        placeholder_ids,
        marks,
    )
    return [row for row in rows if row.pk in unread_ids]


def unread_post_metadata(
    viewer,
    posts,
    *,
    context=None,
    placeholder_ids=(),
    persist_hidden=True,
    account_locked=False,
    recipients_locked=False,
    marks=None,
):
    """Apply the shared unread predicate to ``(pk, board, number, author)`` rows.

    Discovery and read reconciliation need only stable post metadata. Keeping
    this path beside :func:`unread_posts` prevents those background readers
    from fetching private post content just to decide whether an alert remains
    unread.
    """
    rows = list(posts)
    if not rows:
        return []
    context = context or PolicyContext(viewer)
    from evennia.objects.models import ObjectDB

    author_ids = {row[3] for row in rows if row[3] is not None}
    authors = ObjectDB.objects.using(
        context.account._state.db if context.account else None
    ).in_bulk(author_ids)
    visible_ids = set()
    for post_id, _, _, author_id in rows:
        mode = context.mode_for(authors.get(author_id))
        if mode == "hide":
            context.hidden_ids.add(post_id)
        else:
            visible_ids.add(post_id)
    if persist_hidden:
        context.persist_hidden(
            account_locked=account_locked,
            recipients_locked=recipients_locked,
        )
    unread_ids = _unread_ids(
        [(row[0], row[1], row[2]) for row in rows],
        context.account,
        visible_ids,
        placeholder_ids,
        marks,
    )
    return [row for row in rows if row[0] in unread_ids]


def _unread_ids(rows, account, visible_ids, placeholder_ids, marks):
    """Return ids satisfying the shared visibility, mark and receipt checks."""
    from evennia_boards.models import PostReadReceipt

    rows = list(rows)
    if account and account.pk:
        if marks is None:
            marks = read_marks(account, {board_id for _, board_id, _ in rows})
        read_ids = set(
            PostReadReceipt.objects.using(account._state.db)
            .filter(account_id=account.pk, post_id__in=[post_id for post_id, _, _ in rows])
            .values_list("post_id", flat=True)
        )
    else:
        marks = {}
        read_ids = set()
    will_show_ids = set(placeholder_ids)
    return {
        post_id
        for post_id, board_id, post_number in rows
        if post_id in visible_ids
        and post_number > marks.get(board_id, 0)
        and post_id not in read_ids
        and post_id not in will_show_ids
    }


def unread_post_count(
    viewer, posts, *, context=None, placeholder_ids=(), persist_hidden=True, account_locked=False
):
    """Count unread candidates with the single ``unread_posts`` predicate."""
    return len(
        unread_posts(
            viewer,
            posts,
            context=context,
            placeholder_ids=placeholder_ids,
            persist_hidden=persist_hidden,
            account_locked=account_locked,
        )
    )


def unread_on_board(policy, board_id, *, marks=None, will_show_ids=(), persist_hidden=True):
    """Return one board's unread active posts in ``+bb <board>`` order.

    This applies ``unread_posts`` to the posts above the account's mark, the
    same candidates ``+bb/new`` walks. No account, no read state: nothing is
    unread. Nothing on an archived board is either.

    Args:
        policy (PolicyContext): The viewer's policy and account.
        board_id (int): The board.
        marks (dict, optional): A ``read_marks`` lookup to reuse.
        will_show_ids (iterable, optional): Placeholders the caller shows now.
        persist_hidden (bool, optional): Persist hide receipts found here.

    Returns:
        list: Unread ``Post`` rows in ``post_number`` order.
    """
    if not policy.account or not getattr(policy.account, "pk", None):
        return []
    from evennia_boards.models import Post

    if marks is None:
        marks = read_marks(policy.account, [board_id])
    candidates = (
        Post.objects.filter(
            board_id=board_id,
            board__is_archived=False,
            post_number__gt=marks.get(board_id, 0),
        )
        .select_related(*_POST_RELATIONS)
        .order_by("post_number")
    )
    return unread_posts(
        policy.viewer,
        candidates,
        context=policy,
        placeholder_ids=will_show_ids,
        persist_hidden=persist_hidden,
        marks=marks,
    )


def register_policy_snapshot(sender, viewer, kind=None, **kwargs):
    """Persist old-policy hides before Social changes an effective policy."""
    if kind not in (None, "boards"):
        return
    account = account_for(viewer)
    if not account:
        return
    # Social calls this from inside its atomic Account lock. Refresh Attributes
    # before constructing the old-policy context, then include archived posts.
    account.attributes.reset_cache()
    from evennia.objects.models import ObjectDB

    from evennia_boards.models import Post

    context = PolicyContext(account)
    if context.staff:
        return
    # Policy is per author: ask once per distinct author, then collect their
    # posts, rather than walking every post row inside the account lock.
    author_ids = (
        Post.all_objects.exclude(author_id=None)
        .order_by()
        .values_list("author_id", flat=True)
        .distinct()
    )
    hidden_authors = [
        author.pk
        for author in ObjectDB.objects.filter(pk__in=author_ids)
        if context.mode_for(author) == "hide"
    ]
    if hidden_authors:
        context.hidden_ids.update(
            Post.all_objects.filter(author_id__in=hidden_authors).values_list("pk", flat=True)
        )
    context.persist_hidden(account_locked=True)
