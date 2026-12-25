"""The staff dashboard page. Its table is in ``web/website/staff_dashboard.py``."""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.views.generic import TemplateView

from web.website.permissions import is_staff_user
from web.website.staff_dashboard import build_dashboard


class StaffDashboardView(LoginRequiredMixin, TemplateView):
    """What is waiting in each staff queue, for accounts that pass the staff lock.

    Django's ``is_staff`` flag is not enough on its own; it only adds the admin link.
    """

    template_name = "website/staff_dashboard.html"

    def get(self, request, *args, **kwargs):
        if not is_staff_user(request):
            raise PermissionDenied
        response = super().get(request, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["dashboard"] = build_dashboard(self.request)
        return context
