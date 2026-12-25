# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
DRF viewsets for the evennia_plots API.

Authentication: SessionAuthentication (explicit — does not rely on global
REST_FRAMEWORK defaults). Requires IsAuthenticated.

Routes:
    GET /api/v1/plots/       PlotThreadViewSet list
    GET /api/v1/plots/<pk>/  PlotThreadViewSet detail

Filtering:
    tag=<partial name>
    status=active|proposed|concluded|archived
    quiet=true|false

Quiet plots are left out of the list unless tag or quiet=true asks for them.
"""

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.authentication import SessionAuthentication
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ReadOnlyModelViewSet

from evennia_plots.api.filters import PlotThreadFilter
from evennia_plots.api.pagination import PlotsCursorPagination
from evennia_plots.api.serializers import PlotThreadSerializer
from evennia_plots.models import PlotThread
from evennia_plots.permissions import is_staff_user
from evennia_plots.quiet import mark_quiet


class PlotThreadViewSet(ReadOnlyModelViewSet):
    """Active public and invite-only plots, with their owners and threads.

    Staff see plots of every status and privacy. Quiet plots are left out of
    the list by default, for everyone; their detail pages always work.

    Filtering:
        tag=<partial name>  (includes quiet plots)
        status=active|proposed|concluded|archived  (active means not quiet)
        quiet=true|false
    """

    serializer_class = PlotThreadSerializer
    authentication_classes = [SessionAuthentication]  # noqa: RUF012
    permission_classes = [IsAuthenticated]  # noqa: RUF012
    pagination_class = PlotsCursorPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]  # noqa: RUF012
    filterset_class = PlotThreadFilter
    ordering_fields = ["created_at", "plot_number"]  # noqa: RUF012
    ordering = ["-created_at"]  # noqa: RUF012

    def get_queryset(self):
        related = ("tags", "owners", "story_threads__interests")
        if is_staff_user(self.request):
            return PlotThread.objects.prefetch_related(*related).order_by("-created_at")
        return (
            PlotThread.objects.filter(
                status=PlotThread.Status.ACTIVE,
                privacy__in=[PlotThread.Privacy.PUBLIC, PlotThread.Privacy.INVITE_ONLY],
            )
            .prefetch_related(*related)
            .order_by("-created_at")
        )

    def filter_queryset(self, queryset):
        """Filter lists only, so a quiet plot can still be opened directly."""
        return super().filter_queryset(queryset) if self.action == "list" else queryset

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        return page if page is None else mark_quiet(page)

    def get_object(self):
        [plot] = mark_quiet([super().get_object()])
        return plot
