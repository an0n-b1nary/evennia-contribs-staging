# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Web views for evennia_boards. Requires [web] extra.

Reading:
    /boards/                            BoardListView
    /boards/<pk>/                       BoardDetailView
    /boards/<pk>/posts/<post_id>/       PostDetailView
    /boards/<pk>/mark-read/             BoardMarkReadView (POST only)

Authoring (login + active puppet required):
    /boards/<pk>/new/                   PostCreateView
    /boards/<pk>/posts/<post_id>/reply/ PostReplyView
    /boards/<pk>/posts/<post_id>/edit/  PostEditView

Managing boards (staff, no character needed):
    /boards/new/                        BoardCreateView
    /boards/<pk>/edit/                  BoardEditView
    /boards/<pk>/archive/               BoardArchiveView (GET confirms, POST archives)
    /boards/<pk>/restore/               BoardRestoreView (POST only)
    /boards/archived/                   BoardArchivedListView

Read state follows ``+bb``: listing a board marks nothing read but the
placeholders it shows, opening a post marks that post read, and Mark board
read does what ``+bb/catchup <board>`` does. Every write goes through
``evennia_boards.presentation``.

Permission rules:
    - Read-only boards: non-staff cannot post or reply.
    - PostEditView: author or staff (BOARDS_STAFF_LOCK) may edit.
    - Archived boards: nobody can post, reply or edit, staff included.
    - The views for managing boards: web staff only.
    - Edit snapshots old content via PostVersion before mutating.

Wire into your game's URLconf::

    from django.urls import include, path
    urlpatterns += [path("", include(("evennia_boards.urls", "evennia_boards")))]
"""

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic import DetailView, FormView, ListView, TemplateView, View
from evennia.objects.models import ObjectDB

from evennia_boards.authoring import BoardsAuthoringMixin, BoardStaffMixin
from evennia_boards.forms import BoardEditForm, BoardForm, PostEditForm, PostForm
from evennia_boards.models import Board, BoardArchived, Post
from evennia_boards.permissions import get_character_id, is_staff_user
from evennia_boards.presentation import (
    HIDDEN_PARENT_LABEL,
    catch_up,
    commit_rendered_state,
    read_marks,
    unread_on_board,
    web_policy,
)
from evennia_boards.services import (
    BoardError,
    TypeChangeUnconfirmed,
    archive_board,
    archive_text,
    board_position,
    create_board,
    restore_board,
    update_board,
)


def _records_reads(request):
    """True when rendering this request should write read state.

    Only a logged-in GET does. A HEAD gets the same headers with no body, so
    the visitor saw nothing and nothing is marked read.
    """
    return request.method == "GET" and getattr(request.user, "is_authenticated", False)


def _board_url(board):
    """The page for one board."""
    return reverse("evennia_boards:board-detail", kwargs={"pk": board.pk})


def _post_url(post):
    """The post page for one post."""
    return reverse("evennia_boards:post-detail", kwargs={"pk": post.board_id, "post_id": post.pk})


class BoardListView(ListView):
    """Boards with their latest post and account-specific web unread state."""

    model = Board
    template_name = "evennia_boards/board_list.html"
    context_object_name = "boards"

    def get_queryset(self):
        return Board.objects.all()

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        account = self.request.user
        if _records_reads(self.request):
            ids = tuple(getattr(self, "_placeholder_ids", ()))
            response.add_post_render_callback(
                lambda rendered: commit_rendered_state(account, placeholder_ids=ids)
            )
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Bulletin Boards"
        account = self.request.user
        context["show_unread"] = account.is_authenticated
        # The prefilter and the unread predicate both use request.user's read
        # state (web_policy), so the prefilter is only an optimization.
        marks = read_marks(account) if account.is_authenticated else {}
        boards = list(context["boards"])
        context["boards"] = boards
        context["is_staff"] = is_staff_user(self.request)
        policy = web_policy(self.request, staff=context["is_staff"])
        rows = list(
            Post.objects.filter(board_id__in=[board.pk for board in boards])
            .select_related("author", "board", "parent_post", "parent_post__author")
            .order_by("board_id", "-post_number")
        )
        projected = policy.project_many(rows)
        latest_by_board = {}
        for row in rows:
            safe = projected[row.pk]
            if safe is not None and row.board_id not in latest_by_board:
                latest_by_board[row.board_id] = safe

        placeholder_ids = []
        for board in boards:
            latest = latest_by_board.get(board.pk)
            board.latest = latest
            if latest and latest.is_placeholder:
                placeholder_ids.append(latest.pk)
            board.unread_count = (
                len(unread_on_board(policy, board.pk, marks=marks, will_show_ids=placeholder_ids))
                if account.is_authenticated
                else 0
            )
        self._placeholder_ids = tuple(placeholder_ids)
        return context


class BoardDetailView(DetailView):
    """A board's posts by number, title, author and date, without content.

    Supports ``?show_replies=0`` to list top-level posts only. Listing marks
    nothing read except the placeholders it shows, and never moves the board
    mark. Unread badges, the unread count and the Mark board read button use
    ``unread_on_board`` over the whole board. An archived board opens by link,
    with none of those and no way to post.
    """

    model = Board
    template_name = "evennia_boards/board_detail.html"
    context_object_name = "board"

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        account = self.request.user
        if _records_reads(self.request):
            ids = tuple(getattr(self, "_placeholder_ids", ()))
            # Listing a board marks nothing read but the placeholders it shows.
            response.add_post_render_callback(
                lambda rendered: commit_rendered_state(account, placeholder_ids=ids)
            )
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        board = self.object
        context["page_title"] = f"Board: {board.name}"
        posts = Post.objects.filter(board=board).order_by("post_number")
        show_replies = self.request.GET.get("show_replies", "1")
        if show_replies != "1":
            posts = posts.filter(parent_post__isnull=True)
        rows = list(posts.select_related("author", "board", "parent_post", "parent_post__author"))
        is_staff = is_staff_user(self.request)
        policy = web_policy(self.request, staff=is_staff)
        projected = policy.project_many(rows)
        context["posts"] = [projected[row.pk] for row in rows if projected[row.pk] is not None]
        self._placeholder_ids = tuple(post.pk for post in context["posts"] if post.is_placeholder)
        show_unread = self.request.user.is_authenticated and not board.is_archived
        # The count and the button cover the whole board, replies included.
        unread = (
            unread_on_board(policy, board.pk, will_show_ids=self._placeholder_ids)
            if show_unread
            else []
        )
        character_id = get_character_id(self.request.user)
        context.update(
            show_replies=show_replies == "1",
            show_unread=show_unread,
            unread_ids={row.pk for row in unread},
            unread_count=len(unread),
            can_mark_read=bool(unread),
            is_staff=is_staff,
            character_id=character_id,
            can_post=bool(character_id)
            and not board.is_archived
            and (not board.is_read_only or is_staff),
            post_is_staff_action=board.is_read_only,
        )
        return context


class PostDetailView(TemplateView):
    """One post with its reply headers, as ``+bb <board>/<post>`` shows it.

    Opening the page marks that post read for the logged-in account after it
    renders. Replies listed under it stay unread unless they are shown as
    placeholders. A placeholder root is read, not opened, and a hidden root
    with visible replies opens nothing. Archived posts, posts from another
    board, and hidden roots with no visible reply are 404, as in game.

    The next-unread link names the post ``+bb/new`` would open next if this
    board were your only subscription, after this one is read. The
    next-unread link points at a post and does not show it. A placeholder
    named there stays unread until opened, like ``+bb/new`` choosing it.
    """

    template_name = "evennia_boards/post_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        board = get_object_or_404(Board, pk=self.kwargs["pk"])
        root = get_object_or_404(
            Post.objects.select_related("author", "board", "parent_post", "parent_post__author"),
            pk=self.kwargs["post_id"],
            board=board,
        )
        is_staff = is_staff_user(self.request)
        policy = web_policy(self.request, staff=is_staff)
        thread = policy.open_thread(root)
        if not thread.found:
            raise Http404("No such post.")
        self._policy, self._thread = policy, thread
        post = thread.root
        character_id = get_character_id(self.request.user)
        can_edit = (
            post is not None
            and bool(character_id)
            and not board.is_archived
            and (character_id == post.author_id or is_staff)
        )
        context.update(
            board=board,
            thread=thread,
            post=post,
            replies=thread.replies,
            hidden_root_label=HIDDEN_PARENT_LABEL if post is None else None,
            parent_linkable=bool(root.parent_post_id)
            and root.parent_post is not None
            and not root.parent_post.is_archived,
            is_staff=is_staff,
            character_id=character_id,
            can_reply=bool(character_id)
            and post is not None
            and not board.is_archived
            and (not board.is_read_only or is_staff),
            reply_is_staff_action=board.is_read_only,
            can_edit=can_edit,
            edit_is_staff_action=can_edit and character_id != post.author_id,
            page_title=(
                HIDDEN_PARENT_LABEL if post is None else f"Post #{post.post_number}: {post.title}"
            ),
        )
        show_unread = self.request.user.is_authenticated and not board.is_archived
        rows = []
        if show_unread:
            will_show = (*thread.opened_ids, *thread.placeholder_ids)
            rows = unread_on_board(policy, board.pk, will_show_ids=will_show, persist_hidden=False)
        context["show_unread"] = show_unread
        # Like +bb <board>/<post>, persist hides only for the thread shown here.
        next_row = rows[0] if rows else None
        context["next_unread"] = (
            policy.project_many([next_row], persist_hidden=False)[next_row.pk] if next_row else None
        )
        context["reply_unread_ids"] = {row.pk for row in rows}
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        response["Cache-Control"] = "private, no-store"
        if _records_reads(self.request):
            policy, thread = self._policy, self._thread
            response.add_post_render_callback(lambda rendered: policy.commit_thread(thread))
        return response


class BoardMarkReadView(View):
    """Mark a board read, as ``+bb/catchup <board>`` does. POST only.

    GET and HEAD get 405. Django's CSRF middleware checks the token. Catch-up
    takes the account lock and reads the newest active post inside it, so a
    post created after that read stays unread, the same as typing
    ``+bb/catchup <board>``.
    """

    http_method_names = ("post",)

    def post(self, request, pk):
        board = get_object_or_404(Board, pk=pk)
        board_url = reverse("evennia_boards:board-detail", kwargs={"pk": board.pk})
        if not getattr(request.user, "is_authenticated", False):
            # The host's settings.LOGIN_URL, which returns here after login.
            return redirect_to_login(board_url)
        if board.is_archived:
            messages.error(request, "This board is archived.", fail_silently=True)
            return HttpResponseRedirect(board_url)
        catch_up(request.user, [board.pk])
        messages.success(request, f"Marked {board.name} read.", fail_silently=True)
        return HttpResponseRedirect(board_url)


class BoardCreateView(BoardStaffMixin, FormView):
    """Create a board."""

    form_class = BoardForm
    template_name = "evennia_boards/board_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "New board"
        context["cancel_url"] = reverse("evennia_boards:board-list")
        return context

    def form_valid(self, form):
        try:
            board = create_board(**form.cleaned_data)
        except BoardError as error:
            form.add_error(error.field, str(error))
            return self.form_invalid(form)
        messages.success(self.request, f"Created {board.name}.", fail_silently=True)
        return HttpResponseRedirect(_board_url(board))


class BoardEditView(BoardStaffMixin, FormView):
    """Edit a board, saving only the fields changed on the page.

    A type change that affects recent posts shows the form again with a
    warning and a confirmation token. Nothing is saved until that is sent.
    An archived board has no form. A page left open since before gets the
    service's refusal.
    """

    form_class = BoardEditForm
    template_name = "evennia_boards/board_form.html"

    def _get_board(self):
        if not hasattr(self, "_board"):
            self._board = get_object_or_404(Board, pk=self.kwargs["pk"])
        return self._board

    def get(self, request, *args, **kwargs):
        if self._get_board().is_archived:
            raise PermissionDenied("This board is archived. Restore it before changing it.")
        return super().get(request, *args, **kwargs)

    def get_initial(self):
        board = self._get_board()
        return {
            "name": board.name,
            "description": board.description,
            "board_type": board.board_type,
            "is_read_only": board.is_read_only,
            "position": board_position(board),
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        board = self._get_board()
        context["board"] = board
        context["page_title"] = f"Edit {board.name}"
        context["cancel_url"] = _board_url(board)
        return context

    def form_valid(self, form):
        try:
            change = update_board(
                self._get_board(),
                {field: form.cleaned_data[field] for field in form.changed_data},
                account_id=self.request.user.pk,
                token=self.request.POST.get("type_token", ""),
            )
        except TypeChangeUnconfirmed as preview:
            return self.render_to_response(self.get_context_data(form=form, preview=preview))
        except BoardError as error:
            form.add_error(error.field, str(error))
            return self.form_invalid(form)
        text = f"Saved {change.board.name}." if change.changed else "No changes to save."
        messages.success(self.request, text, fail_silently=True)
        return HttpResponseRedirect(_board_url(change.board))


class BoardArchiveView(BoardStaffMixin, TemplateView):
    """Say what archiving a board does, then archive it on POST."""

    template_name = "evennia_boards/board_archive.html"

    def get(self, request, *args, **kwargs):
        self.board = get_object_or_404(Board, pk=self.kwargs["pk"])
        if self.board.is_archived:
            messages.error(request, f"{self.board.name} is already archived.", fail_silently=True)
            return HttpResponseRedirect(_board_url(self.board))
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["board"] = self.board
        context["archive_text"] = archive_text(self.board)
        context["page_title"] = f"Archive {self.board.name}?"
        context["cancel_url"] = _board_url(self.board)
        return context

    def post(self, request, pk):
        board = get_object_or_404(Board, pk=pk)
        try:
            board = archive_board(board, request.user)
        except BoardError as error:
            messages.error(request, str(error), fail_silently=True)
        else:
            messages.success(request, f"Archived {board.name}.", fail_silently=True)
        return HttpResponseRedirect(_board_url(board))


class BoardRestoreView(BoardStaffMixin, View):
    """Restore an archived board, last in ``+bb``. POST only."""

    http_method_names = ("post",)

    def handle_no_permission(self):
        # Coming back here after login would be a GET, which this view refuses.
        return redirect_to_login(reverse("evennia_boards:board-archived"), self.login_url)

    def post(self, request, pk):
        board = get_object_or_404(Board, pk=pk)
        try:
            board = restore_board(board)
        except BoardError as error:
            messages.error(request, str(error), fail_silently=True)
        else:
            messages.success(
                request, f"Restored {board.name} as board {board.order}.", fail_silently=True
            )
        return HttpResponseRedirect(_board_url(board))


class BoardArchivedListView(BoardStaffMixin, ListView):
    """Archived boards, each with a Restore button."""

    template_name = "evennia_boards/board_archived_list.html"
    context_object_name = "boards"

    def get_queryset(self):
        return Board.all_objects.filter(is_archived=True).order_by("name")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Archived boards"
        return context


class PostCreateView(BoardsAuthoringMixin, FormView):
    """Create a new top-level post on a board."""

    form_class = PostForm
    template_name = "evennia_boards/post_form.html"

    def _get_board(self):
        if not hasattr(self, "_board"):
            self._board = get_object_or_404(Board, pk=self.kwargs["pk"])
        return self._board

    def get_permission_target(self):
        return self._get_board()

    def check_permission(self, character_id, target):
        if target.is_archived:
            raise BoardArchived(target)
        if target.is_read_only and not is_staff_user(self.request):
            raise PermissionDenied("This board is read-only.")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        board = self._get_board()
        context["board"] = board
        context["page_title"] = f"New Post on {board.name}"
        context["cancel_url"] = reverse("evennia_boards:board-detail", kwargs={"pk": board.pk})
        return context

    def form_valid(self, form):
        character_id = self.get_character()
        board = self._get_board()
        character = get_object_or_404(ObjectDB, pk=character_id)
        post = Post.create_post(
            board=board,
            author=character,
            title=form.cleaned_data["title"],
            content=form.cleaned_data["content"],
            author_account=self.request.user,
        )
        messages.success(self.request, f"Post created on {board.name}.", fail_silently=True)
        return HttpResponseRedirect(_post_url(post))


class PostReplyView(BoardsAuthoringMixin, FormView):
    """Create a reply to an existing post."""

    form_class = PostForm
    template_name = "evennia_boards/post_form.html"

    def _get_board(self):
        if not hasattr(self, "_board"):
            self._board = get_object_or_404(Board, pk=self.kwargs["pk"])
        return self._board

    def _get_parent_post(self):
        if not hasattr(self, "_parent_post"):
            self._parent_post = get_object_or_404(
                Post, pk=self.kwargs["post_id"], board=self._get_board()
            )
        return self._parent_post

    def get_permission_target(self):
        return self._get_board()

    def check_permission(self, character_id, target):
        if target.is_archived:
            raise BoardArchived(target)
        if target.is_read_only and not is_staff_user(self.request):
            raise PermissionDenied("This board is read-only.")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        board = self._get_board()
        parent = self._get_parent_post()
        context["board"] = board
        policy = web_policy(self.request, staff=is_staff_user(self.request))
        parent_view = policy.project(parent)
        context["parent_post_number"] = parent.post_number
        self._placeholder_parent_id = None
        if parent_view is None:
            context["parent_post"] = None
            context["parent_post_label"] = HIDDEN_PARENT_LABEL
            context["page_title"] = f"Reply to #{parent.post_number}: {HIDDEN_PARENT_LABEL}"
        else:
            context["parent_post"] = parent_view
            context["parent_post_label"] = None
            if parent_view.is_placeholder:
                self._placeholder_parent_id = parent.pk
            context["page_title"] = f"Reply to #{parent.post_number}: {parent_view.title}"
        # A hidden parent may have no page to go back to.
        context["cancel_url"] = (
            _post_url(parent)
            if parent_view is not None
            else reverse("evennia_boards:board-detail", kwargs={"pk": board.pk})
        )
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        parent_id = getattr(self, "_placeholder_parent_id", None)
        account = self.request.user
        if parent_id and getattr(account, "is_authenticated", False):
            response.add_post_render_callback(
                lambda rendered: commit_rendered_state(account, placeholder_ids=(parent_id,))
            )
        return response

    def form_valid(self, form):
        character_id = self.get_character()
        board = self._get_board()
        parent = self._get_parent_post()
        character = get_object_or_404(ObjectDB, pk=character_id)
        reply = Post.create_post(
            board=board,
            author=character,
            title=form.cleaned_data["title"],
            content=form.cleaned_data["content"],
            parent_post=parent,
            author_account=self.request.user,
        )
        messages.success(self.request, f"Reply posted on {board.name}.", fail_silently=True)
        return HttpResponseRedirect(_post_url(reply))


class PostEditView(BoardsAuthoringMixin, FormView):
    """Edit an existing post. Snapshots old content in PostVersion before saving."""

    form_class = PostEditForm
    template_name = "evennia_boards/post_edit_form.html"

    def _get_post(self):
        if not hasattr(self, "_post"):
            self._post = get_object_or_404(
                Post, pk=self.kwargs["post_id"], board_id=self.kwargs["pk"]
            )
        return self._post

    def get_permission_target(self):
        return self._get_post()

    def check_permission(self, character_id, target):
        if target.board.is_archived:
            raise BoardArchived(target.board)
        if target.author_id != character_id and not is_staff_user(self.request):
            raise PermissionDenied("You can only edit your own posts.")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["instance"] = self._get_post()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        post = self._get_post()
        context["post"] = post
        context["board"] = post.board
        context["page_title"] = f"Edit Post #{post.post_number}"
        context["cancel_url"] = _post_url(post)
        return context

    def form_valid(self, form):
        character_id = self.get_character()
        post = self._get_post()
        character = get_object_or_404(ObjectDB, pk=character_id)
        post.edit(character, form.cleaned_data["content"], title=form.cleaned_data["title"])
        messages.success(self.request, "Post updated.", fail_silently=True)
        return HttpResponseRedirect(_post_url(post))
