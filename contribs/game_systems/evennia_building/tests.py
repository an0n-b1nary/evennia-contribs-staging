"""Behavioral tests shared by full-partner and core-only fresh-process profiles."""

import re
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import RequestFactory, override_settings
from django.urls import include, path, reverse
from evennia.objects.models import ObjectDB
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTestMixin, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from . import lifecycle, services, signals
from .access import can_enter, can_teleport, owner_of, room_permission
from .map_nesting import GENERATED_DIRECTION_CATEGORY, MANAGED_INWARD, reconcile_inward
from .models import BuildAudit, BuildProject, BuildReview, BuildSubmission, Property, RoomOverride
from .request_form import FORM, FORM_KEY
from .visibility import room_visibility

ACK = "My submitted content may be reused."
# Tests that expect a stored fallback 'in' approve with stock exits: on a host
# whose exits use the Maps mixin, Maps may own the inward trigger instead.
STOCK_EXIT = "evennia.objects.objects.DefaultExit"


def managed_in(exit):
    """Return True when the exit holds Building's generated fallback 'in', in cache and DB."""
    cached = exit.aliases.has(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY)
    stored = exit.db_tags.filter(
        db_key=MANAGED_INWARD, db_category=GENERATED_DIRECTION_CATEGORY
    ).exists()
    if cached != stored:
        raise AssertionError(f"Alias cache and database disagree for exit #{exit.pk}.")
    return stored


def answering_in(room):
    """Return the exits in a room that store an 'in' trigger, by key or alias."""
    return [
        exit
        for exit in ObjectDB.objects.filter(db_location=room, db_destination__isnull=False)
        if "in" in {exit.key.casefold(), *(alias.casefold() for alias in exit.aliases.all())}
    ]


# A contrib-only suite runs under a host URLconf that need not mount Building.
# Evennia's routes come along because website/base.html reverses them.
urlpatterns = [
    path("building/", include("evennia_building.urls")),
    *evennia_default_urlpatterns,
]


@override_settings(
    ROOT_URLCONF=__name__,
    BUILDING_REVEALED=True,
    BUILDING_REUSE_ACKNOWLEDGEMENT=ACK,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    LINKS_ROOM_PERMISSION="evennia_building.access.room_permission",
    LINKS_ROOM_OWNER="evennia_building.access.owner_of",
)
class TestInteriors(EvenniaCommandTestMixin, EvenniaTest):
    def setUp(self):
        super().setUp()
        self.project = services.new_project(self.char2, "Garden home")
        self.entry = self.project.rooms.get(entry=True)
        self.room1.db.room_type = "ic"
        self.room1.db.allow_teleport = "public"
        services.attach(self.char2, self.project, self.room1, "garden home")
        self.project.refresh_from_db()

    def submit(self):
        self.project.refresh_from_db()
        return services.submit(
            self.char2, self.project, expected_version=self.project.version, acknowledgement=ACK
        )

    def approve(self, submission=None):
        submission = submission or self.submit()
        services.review(
            self.char1,
            submission,
            expected_revision=submission.revision,
            outcome="approved",
            reason="Fits the setting.",
        )
        return Property.objects.get(promotion=submission)

    def neighbour(self, entrance, anchor=None):
        """Submit another owner's home at the same anchor and return its submission."""
        owner = create_object("evennia.objects.objects.DefaultCharacter", key=f"{entrance} owner")
        project = services.new_project(owner, f"{entrance} project")
        services.attach(owner, project, anchor or self.room1, entrance)
        project.refresh_from_db()
        return services.submit(
            owner, project, expected_version=project.version, acknowledgement=ACK
        )

    def shared(self):
        """Approve this home and a neighbour's at room1, both with stock exits."""
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            first = self.approve()
            second = self.approve(self.neighbour("bakery"))
        return first, second

    def extra(self):
        return services.dig(
            self.char2,
            self.project,
            self.entry,
            "Private bedroom",
            door="upstairs",
            floor=1,
            x=0,
            y=0,
        )

    def test_category_derivation_handles_legacy_snapshots_and_frontier_precedence(self):
        from .categories import (
            GRID_EXPANSION,
            PRIVATE_RESIDENCE,
            PUBLIC_SHOP_OR_HANGOUT,
            UNCLASSIFIED,
            category_label,
            snapshot_category_label,
        )

        self.assertEqual(self.project.category_label, PRIVATE_RESIDENCE)
        self.assertEqual(
            BuildProject(kind="interior", purpose="shop").category_label,
            PUBLIC_SHOP_OR_HANGOUT,
        )
        self.assertEqual(category_label("frontier", "home"), GRID_EXPANSION)
        self.assertEqual(category_label("frontier", "shop"), GRID_EXPANSION)
        self.assertEqual(snapshot_category_label({"purpose": "home"}), PRIVATE_RESIDENCE)
        self.assertEqual(
            snapshot_category_label({"kind": "interior", "purpose": "shop"}),
            PUBLIC_SHOP_OR_HANGOUT,
        )
        self.assertEqual(
            snapshot_category_label({"kind": "frontier", "purpose": "home"}), GRID_EXPANSION
        )
        self.assertEqual(
            snapshot_category_label({"kind": ["malformed"], "purpose": "home"}), UNCLASSIFIED
        )
        self.assertEqual(
            BuildSubmission(snapshot={"purpose": "home"}).category_label, PRIVATE_RESIDENCE
        )

    def test_web_category_rows_follow_each_frozen_revision(self):
        from . import views

        creation_form = views.ProjectForm().as_p()
        self.assertIn("Private residence", creation_form)
        self.assertIn("Public shop or hangout", creation_form)
        self.assertIn("Grid expansion (public frontier or settlement)", creation_form)
        purpose_form = views.ActionForm(actions={"purpose"}, selected="purpose").as_p()
        self.assertIn("Private residence", purpose_form)
        self.assertIn("Public shop or hangout", purpose_form)
        self.assertIn("remains a Grid expansion", purpose_form)

        first = self.submit()
        services.withdraw(
            self.char2, first, expected_revision=first.revision, reason="Revise category"
        )
        self.project.refresh_from_db()
        services.edit_project(
            self.char2, self.project, purpose="shop", expected_version=self.project.version
        )
        second = self.submit()

        request = RequestFactory().get("/building/")
        request.user = self.account2
        request.session = {}
        with patch("evennia_building.views.web_character", return_value=self.char2):
            project_html = views.index(request).content.decode()
            detail_html = views.project_detail(request, self.project.pk).content.decode()
            first_html = views.submission_detail(request, first.pk).content.decode()
            second_html = views.submission_detail(request, second.pk).content.decode()

        project_url = reverse("evennia_building:project", args=[self.project.pk])
        project_item = next(
            item
            for item in re.findall(r"<li\b[^>]*>.*?</li>", project_html, re.DOTALL)
            if f'href="{project_url}"' in item
        )
        self.assertIn("Public shop or hangout", project_item)
        self.assertIn("Category: Public shop or hangout", detail_html)
        self.assertIn("Revision 1</a> — Private residence", detail_html)
        self.assertIn("Revision 2</a> — Public shop or hangout", detail_html)
        self.assertIn("Category: Private residence", first_html)
        self.assertIn("Category: Public shop or hangout", second_html)

        request.user = self.account
        with patch("evennia_building.views.web_character", return_value=self.char1):
            staff_html = views.index(request).content.decode()
        submission_url = reverse("evennia_building:submission", args=[second.pk])
        pending_item = next(
            item
            for item in re.findall(r"<li\b[^>]*>.*?</li>", staff_html, re.DOTALL)
            if f'href="{submission_url}"' in item
        )
        self.assertIn("revision 2</a> — Public shop or hangout", pending_item)

    def test_jobs_binding_uses_saved_schema_for_legacy_and_current_revisions(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestSubmission

        from .jobs import _binding

        first = self.submit()
        linked = RequestSubmission.objects.get(pk=first.jobs_submission_id)
        self.assertEqual(linked.answers["category"], "Private residence")
        self.assertEqual(set(linked.answers), {"snapshot", "summary", "link", "category"})
        legacy_schema = deepcopy(linked.schema)
        legacy_schema["questions"] = [
            question for question in legacy_schema["questions"] if question["key"] != "category"
        ]
        legacy_answers = {
            "snapshot": first.fingerprint,
            "summary": f"{first.snapshot['name']} — revision {first.revision}, {len(first.snapshot['rooms'])} rooms",
            "link": f"/building/submissions/{first.pk}/",
        }
        linked.schema["questions"] = [
            question for question in linked.schema["questions"] if question["key"] != "category"
        ]
        linked.answers = legacy_answers
        linked.save(update_fields=["schema", "answers"])
        self.assertEqual(linked.answers, legacy_answers)
        self.assertEqual(_binding(linked).pk, first.pk)

        services.review(
            self.char1,
            first,
            expected_revision=first.revision,
            outcome="changes_requested",
            reason="Please revise this proposal.",
        )
        first_snapshot = deepcopy(first.snapshot)
        first_fingerprint = first.fingerprint
        self.project.refresh_from_db()
        services.edit_project(
            self.char2,
            self.project,
            purpose="shop",
            expected_version=self.project.version,
        )
        second = self.submit()
        revised = RequestSubmission.objects.get(pk=second.jobs_submission_id)
        self.assertEqual(revised.job_id, linked.job_id)
        self.assertEqual(revised.answers["category"], "Public shop or hangout")
        self.assertEqual(_binding(revised).pk, second.pk)
        first.refresh_from_db()
        self.assertEqual(first.snapshot, first_snapshot)
        self.assertEqual(first.fingerprint, first_fingerprint)
        self.assertEqual(first.category_label, "Private residence")
        self.assertEqual(second.category_label, "Public shop or hangout")
        linked.refresh_from_db()
        self.assertEqual(linked.schema, legacy_schema)
        self.assertEqual(linked.answers, legacy_answers)
        decision = services.review(
            self.char1,
            second,
            expected_revision=second.revision,
            outcome="approved",
            reason="Approve the shop revision.",
        )
        replay = services.review(
            self.char1,
            second,
            expected_revision=second.revision,
            outcome="approved",
            reason="Approve the shop revision.",
        )
        self.assertEqual(replay.pk, decision.pk)
        self.assertEqual(BuildReview.objects.get(submission=first).outcome, "changes_requested")
        self.assertEqual(BuildReview.objects.get(submission=second).outcome, "approved")
        self.assertEqual(Property.objects.filter(promotion=second).count(), 1)

    def test_old_jobs_form_approval_promotes_and_replays_once(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestDecision, RequestSubmission

        old_form = deepcopy(FORM)
        old_form["questions"] = [
            question for question in old_form["questions"] if question["key"] != "category"
        ]

        def original_three_answers(submission):
            return {
                "snapshot": submission.fingerprint,
                "summary": f"{submission.snapshot['name']} — revision {submission.revision}, {len(submission.snapshot['rooms'])} rooms",
                "link": f"/building/submissions/{submission.pk}/",
            }

        with override_settings(JOBS_REQUEST_FORMS={FORM_KEY: old_form}):
            from evennia_jobs.requests import get_request_form

            expected_old_schema = get_request_form(FORM_KEY, owner="evennia_building")
            with patch("evennia_building.jobs.answers_for", side_effect=original_three_answers):
                submission = self.submit()

        linked = RequestSubmission.objects.get(pk=submission.jobs_submission_id)
        expected_answers = {
            "snapshot": submission.fingerprint,
            "summary": f"{submission.snapshot['name']} — revision {submission.revision}, {len(submission.snapshot['rooms'])} rooms",
            "link": f"/building/submissions/{submission.pk}/",
        }
        self.assertEqual(linked.schema, expected_old_schema)
        self.assertEqual(linked.answers, expected_answers)
        self.assertEqual(submission.category_label, "Private residence")

        from . import views

        request = RequestFactory().get("/building/")
        request.user = self.account2
        request.session = {}
        with patch("evennia_building.views.web_character", return_value=self.char2):
            old_submission_html = views.submission_detail(request, submission.pk).content.decode()
        self.assertIn("Category: Private residence", old_submission_html)

        decision = services.review(
            self.char1,
            submission,
            expected_revision=submission.revision,
            outcome="approved",
            reason="Approve this legacy residence.",
        )
        replay = services.review(
            self.char1,
            submission,
            expected_revision=submission.revision,
            outcome="approved",
            reason="Approve this legacy residence.",
        )
        linked.refresh_from_db()
        self.assertEqual(linked.schema, expected_old_schema)
        self.assertEqual(linked.answers, expected_answers)
        self.assertEqual(replay.pk, decision.pk)
        self.assertEqual(RequestDecision.objects.filter(submission=linked).count(), 1)
        self.assertEqual(BuildReview.objects.filter(submission=submission).count(), 1)
        self.assertEqual(Property.objects.filter(promotion=submission).count(), 1)

    def test_web_purpose_post_draft_and_submit_keep_category_scoped(self):
        from . import views

        def call_view(view, data=None, *, query=""):
            request = (
                RequestFactory().post(f"/building/{query}", data)
                if data is not None
                else RequestFactory().get(f"/building/{query}")
            )
            request.user = self.account2
            request.session = {}
            with patch("evennia_building.views.web_character", return_value=self.char2):
                return (
                    view(request, self.project.pk)
                    if view is views.project_detail
                    else view(request)
                )

        creation_response = call_view(
            views.index,
            {"name": "Web shop", "kind": "interior", "purpose": "shop"},
        )
        self.assertEqual(creation_response.status_code, 302)
        project_item = BuildProject.objects.get(name="Web shop")
        self.assertEqual(project_item.category_label, "Public shop or hangout")
        created_projects_html = call_view(views.index).content.decode()
        created_project_url = reverse("evennia_building:project", args=[project_item.pk])
        created_project_item = next(
            item
            for item in re.findall(r"<li\b[^>]*>.*?</li>", created_projects_html, re.DOTALL)
            if f'href="{created_project_url}"' in item
        )
        self.assertIn("Public shop or hangout", created_project_item)
        self.assertEqual(self.project.purpose, "home")

        purpose_response = call_view(
            views.project_detail,
            {"action": "purpose", "version": self.project.version, "value": "shop"},
        )
        self.assertEqual(purpose_response.status_code, 302)
        self.project.refresh_from_db()
        draft_response = call_view(views.project_detail, query="?action=submit")
        draft_html = draft_response.content.decode()
        self.assertIn("Category: Public shop or hangout", draft_html)
        self.assertIn('value="submit"', draft_html)
        self.assertIn(ACK, draft_html)

        submit_response = call_view(
            views.project_detail,
            {
                "action": "submit",
                "version": self.project.version,
                "acknowledgement": ACK,
            },
        )
        self.assertEqual(submit_response.status_code, 302)
        submission = self.project.submissions.get()
        self.assertEqual(submission.category_label, "Public shop or hangout")
        detail_response = call_view(views.project_detail)
        detail_html = detail_response.content.decode()
        self.assertIn("Category: Public shop or hangout", detail_html)
        self.assertIn("Revision 1</a> — Public shop or hangout", detail_html)
        staff_user = self.account
        request = RequestFactory().get("/building/")
        request.user = staff_user
        request.session = {}
        with patch("evennia_building.views.web_character", return_value=self.char1):
            staff_html = views.index(request).content.decode()
        submission_url = reverse("evennia_building:submission", args=[submission.pk])
        pending_item = next(
            item
            for item in re.findall(r"<li\b[^>]*>.*?</li>", staff_html, re.DOTALL)
            if f'href="{submission_url}"' in item
        )
        self.assertIn("Public shop or hangout", pending_item)

    def test_jobs_binding_rejects_malformed_saved_schema_and_wrong_category(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestDecision, RequestSubmission

        from .jobs import _binding

        submission = self.submit()
        linked = RequestSubmission.objects.get(pk=submission.jobs_submission_id)
        original_schema = deepcopy(linked.schema)
        without_category = deepcopy(original_schema)
        without_category["questions"] = [
            question for question in without_category["questions"] if question["key"] != "category"
        ]
        malformed = (
            None,
            {"owner": "evennia_building"},
            {"owner": "evennia_building", "questions": None},
            {"owner": "evennia_building", "questions": "not a list"},
            {"owner": "evennia_building", "questions": [None]},
            {"owner": "evennia_building", "questions": [{"label": "Missing key"}]},
            {"owner": "evennia_building", "questions": [{"key": 1}]},
            {
                "owner": "evennia_building",
                "questions": [{"key": "snapshot"}, {"key": "snapshot"}],
            },
            without_category,
        )
        for schema in malformed:
            with self.subTest(schema=schema):
                linked.schema = schema
                with self.assertRaisesMessage(ValidationError, "authentic Building snapshot"):
                    _binding(linked)
        linked.schema = original_schema

        original_answers = deepcopy(linked.answers)
        for answers in (
            {key: value for key, value in original_answers.items() if key != "category"},
            {**original_answers, "category": "Grid expansion"},
        ):
            with self.subTest(answers=answers):
                linked.answers = answers
                with self.assertRaisesMessage(ValidationError, "authentic Building snapshot"):
                    _binding(linked)
        linked.answers = original_answers

        linked.schema = {"owner": "evennia_building"}
        linked.save(update_fields=["schema"])
        with self.assertRaisesMessage(ValidationError, "authentic Building snapshot"):
            services.review(
                self.char1,
                submission,
                expected_revision=submission.revision,
                outcome="approved",
                reason="Malformed saved question list.",
            )
        self.assertFalse(RequestDecision.objects.exists())
        self.assertFalse(BuildReview.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.state, "submitted")

    def test_legacy_jobs_binding_can_withdraw_without_changing_its_saved_answers(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestSubmission

        submission = self.submit()
        linked = RequestSubmission.objects.get(pk=submission.jobs_submission_id)
        linked.schema["questions"] = [
            question for question in linked.schema["questions"] if question["key"] != "category"
        ]
        expected_answers = {
            "snapshot": submission.fingerprint,
            "summary": f"{submission.snapshot['name']} — revision {submission.revision}, {len(submission.snapshot['rooms'])} rooms",
            "link": f"/building/submissions/{submission.pk}/",
        }
        expected_schema = deepcopy(linked.schema)
        linked.answers = expected_answers
        linked.save(update_fields=["schema", "answers"])
        services.withdraw(
            self.char2,
            submission,
            expected_revision=submission.revision,
            reason="Legacy withdrawal",
        )
        linked.refresh_from_db()
        self.assertEqual(linked.schema, expected_schema)
        self.assertEqual(linked.answers, expected_answers)
        self.assertEqual(BuildReview.objects.get(submission=submission).outcome, "withdrawn")

    def test_obsolete_jobs_form_submission_rolls_back_and_retries_with_current_form(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestSubmission

        obsolete_form = deepcopy(FORM)
        obsolete_form["questions"] = [
            question for question in obsolete_form["questions"] if question["key"] != "category"
        ]
        old_version = self.project.version
        with (
            override_settings(JOBS_REQUEST_FORMS={FORM_KEY: obsolete_form}),
            self.assertRaises(ValidationError),
        ):
            self.submit()

        self.project.refresh_from_db()
        self.assertEqual(self.project.state, "draft")
        self.assertEqual(self.project.version, old_version)
        self.assertFalse(self.project.submissions.exists())
        self.assertFalse(self.project.audit.filter(action="submitted").exists())
        self.assertFalse(RequestSubmission.objects.exists())

        submission = self.submit()
        self.assertEqual(submission.revision, 1)
        self.assertEqual(self.project.submissions.count(), 1)
        self.assertEqual(self.project.audit.filter(action="submitted").count(), 1)
        self.assertEqual(RequestSubmission.objects.count(), 1)

    def test_wrong_persisted_jobs_category_rolls_back_withdrawal_then_recovers(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from copy import deepcopy

        from evennia_jobs.models import RequestDecision, RequestSubmission, RequestWithdrawal

        submission = self.submit()
        linked = RequestSubmission.objects.get(pk=submission.jobs_submission_id)
        original_answers = deepcopy(linked.answers)
        linked.answers = {**original_answers, "category": "Private residence?"}
        linked.save(update_fields=["answers"])

        with self.assertRaisesMessage(ValidationError, "authentic Building snapshot"):
            services.withdraw(
                self.char2,
                submission,
                expected_revision=submission.revision,
                reason="Withdraw after category tampering.",
            )
        linked.refresh_from_db()
        self.assertEqual(linked.answers["category"], "Private residence?")
        self.assertFalse(RequestWithdrawal.objects.filter(submission=linked).exists())
        self.assertFalse(RequestDecision.objects.filter(submission=linked).exists())
        self.assertFalse(BuildReview.objects.filter(submission=submission).exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.state, "submitted")
        self.assertIn(submission, services.pending_submissions())

        linked.answers = original_answers
        linked.save(update_fields=["answers"])
        services.withdraw(
            self.char2,
            submission,
            expected_revision=submission.revision,
            reason="Withdraw after restoring the saved category.",
        )
        self.assertEqual(RequestWithdrawal.objects.filter(submission=linked).count(), 1)
        self.assertEqual(BuildReview.objects.get(submission=submission).outcome, "withdrawn")

    def test_isolation_and_no_general_builder_rights(self):
        room = self.entry.room
        self.assertEqual(room.db.room_type, "ooc")
        self.assertEqual(room.db.allow_teleport, "secret")
        self.assertFalse(room.access(self.char2, "control"))
        self.assertFalse(room_permission(self.char2, room, "describe"))
        self.assertFalse(room_permission(self.char2, room, "configure"))
        self.assertFalse(room_visibility(room))
        self.assertFalse(can_enter(self.char1.location, room))
        self.assertTrue(room_visibility(room, self.char2))
        self.assertFalse(ObjectDB.objects.filter(db_destination=room).exists())
        with self.assertRaises(PermissionDenied):
            services.edit_project(self.char1, self.project, name="Staff as collaborator")

    def test_unsupported_kind_and_apartment_requires_consent(self):
        with self.assertRaisesMessage(ValidationError, "interior or frontier"):
            services.new_project(self.char2, "Unknown", kind="unsupported")
        property = self.approve()
        project = services.new_project(self.char1, "Apartment")
        services.attach(self.char1, project, self.entry.room, "apartment")
        project.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "consent"):
            services.submit(
                self.char1, project, expected_version=project.version, acknowledgement=ACK
            )
        self.assertEqual(property.owner_id, self.char2.pk)

    def test_quotas_include_submitted_and_multiple_projects(self):
        self.submit()
        services.new_project(self.char2, "Second")
        with self.assertRaisesMessage(ValidationError, "open-project"):
            services.new_project(self.char2, "Third")
        with override_settings(BUILDING_ROOM_LIMIT=2):
            second = BuildProject.objects.get(name="Second")
            with self.assertRaisesMessage(ValidationError, "draft-room"):
                services.dig(self.char2, second, second.rooms.get(entry=True), "Extra", x=1)

    def test_frozen_edits_withdraw_revision_and_stale_review(self):
        first = self.submit()
        with self.assertRaises(ValidationError):
            services.edit_project(self.char2, self.project, name="Changed")
        self.assertFalse(room_permission(self.char2, self.entry.room, "describe"))
        services.withdraw(self.char2, first, expected_revision=first.revision, reason="Revision")
        services.edit_project(
            self.char2, self.project, room=self.entry, description="Revised description"
        )
        second = self.submit()
        self.assertEqual(second.revision, 2)
        self.assertEqual(first.snapshot["rooms"][0]["description"], "")
        self.assertEqual(BuildReview.objects.get(submission=first).outcome, "withdrawn")
        with self.assertRaises(ValidationError):
            services.review(
                self.char1, first, expected_revision=1, outcome="approved", reason="Old"
            )
        self.approve(second)
        self.assertEqual(Property.objects.count(), 1)

    def test_changes_requested_and_decline_preserve_distinct_cycles(self):
        first = self.submit()
        services.review(
            self.char1,
            first,
            expected_revision=1,
            outcome="changes_requested",
            reason="More detail",
        )
        second = self.submit()
        services.review(
            self.char1,
            second,
            expected_revision=2,
            outcome="declined",
            reason="Choose another approach",
        )
        third = self.submit()
        self.assertEqual(
            list(self.project.submissions.values_list("revision", flat=True)), [1, 2, 3]
        )
        if apps.is_installed("evennia_jobs"):
            from evennia_jobs.models import RequestSubmission

            one, two, three = [
                RequestSubmission.objects.get(pk=row.jobs_submission_id)
                for row in (first, second, third)
            ]
            self.assertEqual(one.job_id, two.job_id)
            self.assertNotEqual(two.job_id, three.job_id)
        self.assertEqual(BuildReview.objects.get(submission=second).outcome, "declined")

    def test_direct_staff_edit_or_closed_policy_blocks_atomic_review(self):
        first = self.submit()
        self.entry.room.db.desc = "Direct edit"
        with self.assertRaisesMessage(ValidationError, "changed"):
            self.approve(first)
        self.assertFalse(Property.objects.exists())
        self.assertFalse(BuildReview.objects.exists())
        if apps.is_installed("evennia_jobs"):
            from evennia_jobs.models import RequestDecision

            self.assertFalse(RequestDecision.objects.exists())
        self.entry.room.db.desc = ""
        self.entry.room.db.room_mood = "Unreviewed atmosphere"
        with self.assertRaisesMessage(ValidationError, "changed"):
            self.approve(first)
        self.entry.room.attributes.remove("room_mood")
        self.room1.tags.add("closed", category="build_policy")
        with self.assertRaisesMessage(ValidationError, "closed"):
            self.approve(first)

    def test_promotion_preserves_ids_private_stack_and_is_idempotent(self):
        upper = self.extra()
        ids = list(self.project.rooms.values_list("room_id", flat=True))
        submission = self.submit()
        property = self.approve(submission)
        self.assertEqual(sorted(property.rooms.values_list("room_id", flat=True)), sorted(ids))
        self.assertFalse(property.locked)
        self.assertEqual(owner_of(upper.room), self.char2)
        self.assertEqual(upper.room.db.room_type, "ic")
        self.assertEqual(upper.room.db.allow_teleport, "private")
        self.assertTrue(property.departure.access(self.char2, "traverse"))
        if not apps.is_installed("evennia_maps"):
            self.assertEqual(property.entrance.aliases.all(), ["in"])
            self.assertEqual(set(property.departure.aliases.all()), {"out", "o", "outside"})
        self.assertEqual(services.promote(submission, self.char1).pk, property.pk)
        if apps.is_installed("evennia_maps"):
            from evennia_maps.models import RoomTile

            self.assertEqual(
                RoomTile.objects.get(room=upper.room).plane.visibility_room_id, self.entry.room_id
            )

    def test_named_shop_entrances_share_a_street_without_a_generic_trigger(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires actual Maps exit commands and planes")
        from evennia.utils.ansi import strip_ansi

        from evennia_maps.api.views import portals_by_room
        from evennia_maps.models import MapPlane, SpaceNesting
        from evennia_maps.nesting import plane_space, set_nesting
        from evennia_maps.placement import place_tile
        from evennia_maps.test_exit_tags import MapsTestExit, built_triggers

        town = MapPlane.objects.create(name="Town")
        world = MapPlane.objects.create(name="World", zstack="world")
        place_tile(self.room1, town, 0, 0)
        place_tile(self.room2, world, 0, 0)
        set_nesting(town, self.room2)
        services.edit_project(self.char2, self.project, purpose="shop")
        with override_settings(
            BASE_EXIT_TYPECLASS="test_exit_tags.MapsTestExit", TYPECLASS_PATHS=["evennia_maps"]
        ):
            first = self.approve()
            self.assertIsInstance(first.entrance, MapsTestExit)
            self.assertTrue(first.nesting_initialized)
            self.assertEqual(first.entrance.aliases.all(), [])
            self.assertEqual(strip_ansi(first.entrance.get_tagged_name()), "<IN> garden home")
            self.assertEqual(built_triggers(first.entrance), {"garden home", "in"})
            self.assertEqual(set(first.departure.aliases.all()), {"outside"})
            second_project = services.new_project(self.char2, "Second Counter", purpose="shop")
            services.attach(self.char2, second_project, self.room1, "bakery")
            second_project.refresh_from_db()
            second_submission = services.submit(
                self.char2,
                second_project,
                expected_version=second_project.version,
                acknowledgement=ACK,
            )
            with (
                override_settings(BASE_EXIT_TYPECLASS=MapsTestExit),
                self.captureOnCommitCallbacks(execute=True),
            ):
                second = self.approve(second_submission)
            self.assertIsInstance(second.entrance, MapsTestExit)
        self.assertTrue(second.nesting_initialized)
        self.assertEqual(second.entrance.aliases.all(), [])
        self.assertEqual(built_triggers(first.entrance), {"garden home"})
        self.assertEqual(built_triggers(second.entrance), {"bakery"})
        self.assertEqual(
            SpaceNesting.objects.filter(
                parent=plane_space(town), anchor_room_id=self.room1.pk
            ).count(),
            2,
        )
        portals = portals_by_room([self.room1.pk], source_plane=town, staff=True)[self.room1.pk]
        self.assertEqual(
            [(p["direction"], p["exit_names"]) for p in portals],
            [
                ("in", ["garden home"]),
                ("out", ["out"]),
                ("in", ["bakery"]),
            ],
        )
        self.char2.location = self.room1
        self.char2.execute_cmd("bakery")
        self.assertEqual(self.char2.location, second.entrance.destination)
        self.char2.execute_cmd("out")
        self.assertEqual(self.char2.location, self.room1)

        with self.captureOnCommitCallbacks(execute=True):
            lifecycle.archive(self.char1, second, reason="Seasonal closure")
        self.assertEqual(first.entrance.ndb.maps_exit_triggers, {"garden home", "in"})
        with self.captureOnCommitCallbacks(execute=True):
            lifecycle.restore(self.char1, second, reason="Reopened")
        self.assertEqual(first.entrance.ndb.maps_exit_triggers, {"garden home"})
        self.assertEqual(
            SpaceNesting.objects.filter(
                parent=plane_space(town), anchor_room_id=self.room1.pk
            ).count(),
            2,
        )

        # Simulate the legacy default-category boundary aliases on the same
        # real properties, then run the frozen migration operation.
        from types import SimpleNamespace

        from django.db import connection

        from .migrations._nesting_upgrade import categorize_boundary_aliases

        for property in (first, second):
            property.entrance.aliases.add("in")
            property.departure.aliases.add(["out", "o"])
        saved = [services._exit_data(property.entrance) for property in (first, second)]
        categorize_boundary_aliases(apps, SimpleNamespace(connection=connection))
        for property, expected in zip((first, second), saved, strict=True):
            property.entrance.aliases.reset_cache()
            # The moved token is now the managed fallback, which identity leaves out.
            expected = {**expected, "aliases": [a for a in expected["aliases"] if a != "in"]}
            self.assertEqual(services._exit_data(property.entrance), expected)
            self.assertEqual(property.entrance.aliases.all(), ["in"])
            self.assertNotIn("in", built_triggers(property.entrance))
        first.entrance.aliases.add("in")
        categorize_boundary_aliases(apps, SimpleNamespace(connection=connection))
        first.entrance.at_cmdset_get(force_init=True)
        self.assertIn("in", built_triggers(first.entrance))

    def test_mapped_approval_preserves_a_configured_layout_alias(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps to retain the configured layout alias")
        from evennia_maps.models import MapPlane
        from evennia_maps.placement import place_tile
        from evennia_maps.test_exit_tags import MapsTestExit, built_triggers

        place_tile(self.room1, MapPlane.objects.create(name="Street"), 0, 0)
        with override_settings(
            BASE_EXIT_TYPECLASS=MapsTestExit, MAPS_DIRECTION_OFFSETS={"in": (0, 1, 0, "planar")}
        ):
            property = self.approve()
            self.assertTrue(property.nesting_initialized)
            self.assertEqual(property.entrance.get_exit_tag().label, "N")
            self.assertEqual(built_triggers(property.entrance), {"garden home", "n", "north", "in"})
            self.assertEqual(property.departure.aliases.all(), ["outside"])

    def test_mapped_approval_preserves_a_configured_non_layout_alias(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps to retain the configured non-layout alias")
        from evennia_maps.models import MapPlane
        from evennia_maps.placement import place_tile
        from evennia_maps.test_exit_tags import built_triggers

        place_tile(self.room1, MapPlane.objects.create(name="Street"), 0, 0)
        with override_settings(
            BASE_EXIT_TYPECLASS="test_exit_tags.MapsTestExit",
            TYPECLASS_PATHS=["evennia_maps"],
            MAPS_DIRECTION_OFFSETS={"in": (0, 0, 0, "spin"), "twirl": (0, 0, 0, "spin")},
        ):
            property = self.approve()
            self.assertTrue(property.nesting_initialized)
            self.assertEqual(property.entrance.get_exit_tag().label, "TWIRL")
            self.assertEqual(built_triggers(property.entrance), {"garden home", "in", "twirl"})
            self.assertEqual(property.departure.aliases.all(), ["outside"])
            self.char2.location = self.room1
            self.char2.execute_cmd("twirl")
            self.assertEqual(self.char2.location, self.entry.room)

    def test_mapped_stock_exits_keep_the_fallback_aliases(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps to verify attachment alongside stock commands")
        from evennia_maps.models import MapPlane
        from evennia_maps.placement import place_tile

        place_tile(self.room1, MapPlane.objects.create(name="Street"), 0, 0)
        with override_settings(BASE_EXIT_TYPECLASS="evennia.objects.objects.DefaultExit"):
            property = self.approve()
        self.assertTrue(property.nesting_initialized)
        self.assertEqual(property.entrance.aliases.all(), ["in"])
        self.assertEqual(set(property.departure.aliases.all()), {"outside", "out", "o"})
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.entry.room)
        self.char2.execute_cmd("o")
        self.assertEqual(self.char2.location, self.room1)
        # A second interior in the same street: neither keeps the fallback.
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            second = self.approve(self.neighbour("bakery"))
        for row in (property, second):
            self.assertFalse(managed_in(row.entrance))
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.room1)

    def test_deferred_upgrade_preserves_a_staff_clear_for_pending_property(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires retained Maps geometry")
        from django.db import connection

        from evennia_maps.models import MapPlane, RoomTile, SpaceNesting
        from evennia_maps.nesting import plane_space, set_nesting
        from evennia_maps.placement import place_tile

        from .migrations._nesting_upgrade import complete_nesting

        RoomTile.objects.filter(room=self.room1).delete()
        property = self.approve()
        self.assertFalse(property.nesting_initialized)
        self.assertIn("in", property.entrance.aliases.all())
        place_tile(self.room1, MapPlane.objects.create(name="Newly Mapped Street"), 0, 0)
        child = RoomTile.objects.get(room_id=self.entry.room_id).plane
        # flush sends post_migrate without historical apps and cannot attach it.
        config = apps.get_app_config("evennia_building")
        complete_nesting(sender=config, using=connection.alias)
        self.assertFalse(SpaceNesting.objects.filter(child=plane_space(child)).exists())
        set_nesting(child, self.room1)
        set_nesting(child)
        complete_nesting(sender=config, apps=apps, using=connection.alias)
        property.refresh_from_db()
        self.assertTrue(property.nesting_initialized)
        self.assertIsNone(SpaceNesting.objects.get(child=plane_space(child)).parent)

    def test_required_listener_failure_rolls_back_geometry_and_review(self):
        submission = self.submit()
        before = ObjectDB.objects.count()

        def fail(**kwargs):
            raise ValidationError("Partner write failed")

        signals.property_promoted.connect(fail, weak=False)
        try:
            with (
                self.captureOnCommitCallbacks(execute=True) as callbacks,
                self.assertRaisesMessage(ValidationError, "Partner write failed"),
            ):
                self.approve(submission)
            self.assertEqual(callbacks, [])
            self.assertEqual(ObjectDB.objects.count(), before)
            self.assertFalse(Property.objects.exists())
            self.project.refresh_from_db()
            self.assertEqual(self.project.state, "submitted")
        finally:
            signals.property_promoted.disconnect(fail)
        self.approve(submission)

    def test_later_jobs_receiver_failure_restores_promotion_and_cached_objects(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from evennia_jobs.models import RequestDecision
        from evennia_jobs.signals import request_reviewed

        submission = self.submit()

        def fail_after_building(**kwargs):
            self.assertTrue(Property.objects.filter(promotion=submission).exists())
            raise ValidationError("Later Jobs receiver failed")

        request_reviewed.connect(fail_after_building, weak=False)
        try:
            with self.assertRaisesMessage(ValidationError, "Later Jobs receiver failed"):
                self.approve(submission)
            self.assertFalse(Property.objects.exists())
            self.assertFalse(RequestDecision.objects.exists())
            self.assertEqual(self.entry.room.db.room_type, "ooc")
            self.assertEqual(self.entry.room.db.allow_teleport, "secret")
            self.assertFalse(
                ObjectDB.objects.filter(
                    db_location=self.room1, db_destination=self.entry.room
                ).exists()
            )
        finally:
            request_reviewed.disconnect(fail_after_building)
        self.approve(submission)

    def test_resident_guest_scopes_overrides_and_departure(self):
        upper = self.extra()
        property = self.approve()
        guest = create_object("evennia.objects.objects.DefaultCharacter", key="Guest")
        self.assertTrue(can_enter(guest, self.entry.room))
        self.assertFalse(room_visibility(self.entry.room, guest))
        services.set_locked(self.char2, property, True)
        self.assertFalse(can_enter(guest, self.entry.room))
        services.set_resident(self.char2, property, guest)
        self.assertTrue(can_enter(guest, upper.room))
        self.assertTrue(room_visibility(upper.room, guest))
        for action in ("describe", "configure", "transfer", "install", "lock", "admit"):
            self.assertFalse(room_permission(guest, upper.room, action))
        services.set_resident(self.char2, property, guest, can_install=True)
        self.assertTrue(room_permission(guest, upper.room, "install"))
        self.assertFalse(room_permission(guest, upper.room, "manage_places"))
        services.set_resident_place_permission(self.char2, property, guest, allowed=True)
        self.assertTrue(room_permission(guest, upper.room, "manage_places"))
        self.assertTrue(room_permission(guest, upper.room, "install"))
        services.set_resident_place_permission(self.char2, property, guest, allowed=False)
        self.assertFalse(room_permission(guest, upper.room, "manage_places"))
        self.assertTrue(room_permission(guest, upper.room, "install"))
        services.set_override(self.char2, upper.room, [])
        self.assertFalse(can_enter(guest, upper.room))
        self.assertFalse(room_visibility(upper.room, guest))
        self.assertFalse(room_permission(guest, upper.room, "install"))
        self.assertTrue(room_visibility(upper.room, self.char2))
        guest.location = upper.room
        services.set_resident(self.char2, property, guest, remove=True)
        self.assertEqual(guest.location, upper.room)
        outward = self.project.doors.get(source=upper, outward=True).exit
        self.assertTrue(outward.access(guest, "traverse"))
        self.assertTrue(property.departure.access(guest, "traverse"))
        invitation = services.invite(self.char2, property, guest, entry=True, maps=False)
        self.assertFalse(can_enter(guest, self.entry.room))
        services.answer_invitation(guest, invitation, accept=True)
        self.assertTrue(can_enter(guest, self.entry.room))
        self.assertFalse(room_visibility(self.entry.room, guest))
        self.assertFalse(can_enter(guest, upper.room))
        services.invite(self.char2, property, guest, revoke=True)
        self.assertFalse(can_enter(guest, self.entry.room))

    def test_transfer_preserves_objects_and_items_clears_rights(self):
        upper = self.extra()
        property = self.approve()
        item = create_object(
            "evennia.objects.objects.DefaultObject", key="Keepsake", location=upper.room
        )
        new_owner = create_object("evennia.objects.objects.DefaultCharacter", key="New owner")
        services.set_resident(self.char2, property, new_owner, can_install=True)
        before = list(property.rooms.values_list("room_id", flat=True))
        with self.assertRaises(ValidationError):
            services.transfer(self.char1, property, new_owner, expected_owner=0, reason="Wrong")
        services.transfer(
            self.char1, property, new_owner, expected_owner=self.char2.pk, reason="Staff assignment"
        )
        self.assertEqual(owner_of(upper.room), new_owner)
        self.assertEqual(list(property.rooms.values_list("room_id", flat=True)), before)
        self.assertEqual(item.location, upper.room)
        self.assertFalse(property.residents.exists())
        self.assertFalse(room_permission(self.char2, upper.room, "describe"))

    def test_transfer_command_keeps_semicolons_in_reason(self):
        from .commands import CmdBuildAdmin

        property = self.approve()
        new_owner = create_object("evennia.objects.objects.DefaultCharacter", key="New owner")
        self.call(
            CmdBuildAdmin(),
            f"/transfer {property.pk}=#{new_owner.pk} # Owner left; keys handed over",
            caller=self.char1,
        )
        preview = self.call(CmdBuildAdmin(), "/finish", caller=self.char1)
        token = preview.split("+buildadmin/finish ")[-1].split()[0]
        self.call(CmdBuildAdmin(), f"/finish {token}", caller=self.char1)
        property.refresh_from_db()
        self.assertEqual(property.owner_id, new_owner.pk)
        record = BuildAudit.objects.get(property=property, action="transferred")
        self.assertEqual(record.data["reason"], "Owner left; keys handed over")

    def test_stale_discard_then_safe_cleanup_preserves_belongings_and_history(self):
        upper = self.extra()
        token = services.discard_token(self.char2, self.project)
        services.edit_project(self.char2, self.project, room=upper, description="A changed bedroom")
        with self.assertRaisesMessage(ValidationError, "changed"):
            services.discard(self.char2, self.project, token)
        self.char2.db.building_return = self.room1.pk
        self.char2.location = upper.room
        item = create_object(
            "evennia.objects.objects.DefaultObject", key="Keepsake", location=upper.room
        )
        carried = create_object(
            "evennia.objects.objects.DefaultObject", key="Bag", location=self.char2
        )
        ids = list(self.project.rooms.values_list("object_id", flat=True))
        services.discard(self.char2, self.project, services.discard_token(self.char2, self.project))
        self.assertEqual(self.char2.location, self.room1)
        self.assertEqual(item.location, self.room1)
        self.assertEqual(carried.location, self.char2)
        self.assertFalse(ObjectDB.objects.filter(pk__in=ids).exists())
        self.assertTrue(
            BuildAudit.objects.filter(project=self.project, action="discarded").exists()
        )
        services.discard(self.char2, self.project, token)

    def test_discard_fails_without_safe_return(self):
        self.char2.location = self.entry.room
        with override_settings(BUILDING_SAFE_ROOM="#999999"):
            token = services.discard_token(self.char2, self.project)
            with self.assertRaisesMessage(ValidationError, "safe return"):
                services.discard(self.char2, self.project, token)
        self.assertTrue(ObjectDB.objects.filter(pk=self.entry.room_id).exists())

    def test_dark_deploy_and_unmanaged_neutrality(self):
        permission = self.room1.access(self.char2, "control")
        with override_settings(BUILDING_REVEALED=False):
            self.assertIsNone(room_visibility(self.room1, self.char2))
            self.assertIsNone(can_teleport(self.char2, self.room1))
            self.assertEqual(room_permission(self.char2, self.room1, "configure"), permission)
            self.assertIsNone(owner_of(self.room1))
            self.assertFalse(room_visibility(self.entry.room, self.char2))
            with self.assertRaises(PermissionDenied):
                services.new_project(self.char2, "Dark")

    def test_real_privacy_boundaries_and_rendered_pages(self):
        upper = self.extra()
        property = self.approve()
        guest = create_object("evennia.objects.objects.DefaultCharacter", key="Resident")
        services.set_resident(self.char2, property, guest)
        services.set_override(self.char2, upper.room, [])
        if apps.is_installed("evennia_maps"):
            from evennia_maps.models import RoomTile
            from evennia_maps.permissions import is_plane_visible

            with override_settings(
                MAPS_ROOM_VISIBILITY="evennia_building.visibility.room_visibility"
            ):
                self.assertTrue(
                    is_plane_visible(RoomTile.objects.get(room=self.entry.room).plane, viewer=guest)
                )
                self.assertFalse(
                    is_plane_visible(RoomTile.objects.get(room=upper.room).plane, viewer=guest)
                )
        from . import views
        from .api.views import properties

        request = RequestFactory().get("/building/")
        request.user = self.account2
        request.session = {}
        with patch("evennia_building.views.web_character", return_value=guest):
            response = views.property_detail(request, property.pk)
            self.assertNotIn(b"Private bedroom", response.content)
            api = properties(request, pk=property.pk)
            self.assertNotIn("Private bedroom", str(api.data))
        with patch("evennia_building.views.web_character", return_value=self.char2):
            for view, pk in (
                (views.project_detail, self.project.pk),
                (views.submission_detail, property.promotion_id),
                (views.property_detail, property.pk),
            ):
                self.assertEqual(view(request, pk).status_code, 200)

    def test_forged_jobs_pointer_cannot_approve(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Jobs is intentionally absent")
        from evennia_jobs.models import RequestSubmission
        from evennia_jobs.review import review_request

        submission = self.submit()
        linked = RequestSubmission.objects.get(pk=submission.jobs_submission_id)
        linked.answers["snapshot"] = "forged"
        linked.save(update_fields=["answers"])
        with self.assertRaisesMessage(ValidationError, "authentic"):
            review_request(
                job=linked.job,
                reviewer=self.char1,
                outcome="approved",
                reason="Forged",
                expected_revision=linked.revision,
            )
        self.assertFalse(Property.objects.exists())

    def test_native_queue_if_jobs_removed_and_no_duplicate_after_return(self):
        submission = self.submit()
        original = apps.is_installed
        with patch.object(
            apps,
            "is_installed",
            side_effect=lambda label: False if label == "evennia_jobs" else original(label),
        ):
            self.approve(submission)
        self.assertEqual(Property.objects.count(), 1)
        self.approve(submission)
        self.assertEqual(Property.objects.count(), 1)

    def test_requested_environment_needs_explicit_staff_approval(self):
        services.request_environment(self.char2, self.project, {"terrain": ["forest"]})
        submission = self.submit()
        with self.assertRaisesMessage(ValidationError, "explicitly approve"):
            self.approve(submission)
        with self.assertRaises(PermissionDenied):
            services.approve_environment(
                self.char2, submission, expected_revision=1, reason="Owner"
            )
        services.approve_environment(
            self.char1, submission, expected_revision=1, reason="Fits the setting"
        )
        property = self.approve(submission)
        self.assertEqual(set(self.entry.room.db.terrain_tags), {"forest"})
        self.assertEqual(property.provenance["terrain"], ["forest"])
        self.room1.db.terrain_tags = {"water"}
        self.assertEqual(set(self.entry.room.db.terrain_tags), {"forest"})
        self.assertEqual(self.entry.room.db.allow_teleport, "private")

    def test_staff_only_terrain_cannot_be_opened_by_inheritance_or_request(self):
        self.room1.db.terrain_tags = {"restricted"}
        with override_settings(BUILDING_STAFF_ONLY_TERRAINS=("restricted",)):
            services.request_environment(self.char2, self.project, {"terrain": []})
            with self.assertRaisesMessage(ValidationError, "staff-only"):
                self.submit()

    def test_policy_service_authorization_and_precedence(self):
        from .policy import resolve_policy, set_policy

        with self.assertRaises(PermissionDenied):
            set_policy(self.char2, self.room1, "closed")
        set_policy(self.char1, self.room1, "commercial")
        self.assertEqual(resolve_policy(self.room1), "commercial")
        set_policy(self.char1, self.room1, "reset")
        self.assertEqual(resolve_policy(self.room1), "open")
        if apps.is_installed("evennia_regions"):
            from evennia_regions.models import Region, RegionMembership

            region = Region.objects.create(name="Policy region")
            RegionMembership.objects.create(
                region=region, room=self.room1, room_name=self.room1.key, is_primary=True
            )
            set_policy(self.char1, region.pk, "residential", region=True)
            self.assertEqual(resolve_policy(self.room1), "residential")
            set_policy(self.char1, self.room1, "closed")
            self.assertEqual(resolve_policy(self.room1), "closed")

    def test_membership_and_transfer_reject_noncharacters(self):
        property = self.approve()
        for operation in (
            lambda: services.set_resident(self.char2, property, self.room1),
            lambda: services.invite(self.char2, property, self.room1),
            lambda: services.set_override(self.char2, self.entry.room, [self.room1.pk]),
            lambda: services.set_override(self.char2, self.entry.room, [9999999]),
            lambda: services.transfer(
                self.char1, property, self.room1, expected_owner=self.char2.pk, reason="Invalid"
            ),
        ):
            with self.assertRaises(ValidationError):
                operation()

    def test_persisted_exit_edit_invalidates_submission_despite_cached_exit(self):
        self.extra()
        submission = self.submit()
        door = self.project.doors.first().exit
        original = door.key
        ObjectDB.objects.filter(pk=door.pk).update(db_key="Changed outside the cache")
        self.assertEqual(door.key, original)
        with self.assertRaisesMessage(ValidationError, "changed"):
            self.approve(submission)
        self.assertFalse(Property.objects.exists())

    def test_invitation_web_stale_and_invalid_answers_are_readable(self):
        from .views import invitation_answer

        property = self.approve()
        guest = create_object("evennia.objects.objects.DefaultCharacter", key="Web guest")
        invitation = services.invite(self.char2, property, guest)
        services.invite(self.char2, property, guest, revoke=True)
        for answer in ("accept", "invalid"):
            request = RequestFactory().post("/building/invitations/", {"answer": answer})
            request.user = self.account2
            request.session = {}
            with patch("evennia_building.views.web_character", return_value=guest):
                response = invitation_answer(request, invitation.pk)
            self.assertEqual(response.status_code, 400)
            self.assertIn(b"Invitation could not be answered", response.content)

    def test_web_action_forms_submit_edit_and_property_invitation(self):
        from . import views

        request = RequestFactory().post(
            "/building/",
            {
                "action": "description",
                "version": self.project.version,
                "room": self.entry.pk,
                "value": "Web-authored room",
            },
        )
        # attach advanced the persisted version, not this retained model instance.
        self.project.refresh_from_db()
        request.POST = request.POST.copy()
        request.POST["version"] = self.project.version
        request.user = self.account2
        request.session = {}
        with patch("evennia_building.views.web_character", return_value=self.char2):
            response = views.project_detail(request, self.project.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.entry.room.db.desc, "Web-authored room")
        property = self.approve()
        guest = create_object("evennia.objects.objects.DefaultCharacter", key="Invited through web")
        request.POST = request.POST.copy()
        request.POST.update({"action": "invite", "target": guest.pk, "entry": "on"})
        with patch("evennia_building.views.web_character", return_value=self.char2):
            response = views.property_detail(request, property.pk)
        self.assertEqual(response.status_code, 302)
        invitation = property.invitations.get(character=guest)
        self.assertTrue(invitation.entry)
        self.assertFalse(invitation.maps)

        services.set_resident(self.char2, property, guest, can_install=True)
        request.POST = request.POST.copy()
        request.POST.update(
            {"action": "resident_places", "target": guest.pk, "can_manage_places": "on"}
        )
        with patch("evennia_building.views.web_character", return_value=self.char2):
            response = views.property_detail(request, property.pk)
        self.assertEqual(response.status_code, 302)
        resident = property.residents.get(character=guest)
        self.assertTrue(resident.can_manage_places)
        self.assertTrue(resident.can_install)

    def test_commands_edit_live_rooms_through_audited_service(self):
        from .commands import CmdProperty

        property = self.approve()
        self.char2.location = self.entry.room
        resident = create_object(
            "evennia.objects.objects.DefaultCharacter",
            key="Place resident",
            location=self.entry.room,
        )
        services.set_resident(self.char2, property, resident)
        self.call(CmdProperty(), f"/placegrant #{resident.pk}", caller=self.char2)
        self.assertTrue(property.residents.get(character=resident).can_manage_places)
        self.call(CmdProperty(), f"/placerevoke #{resident.pk}", caller=self.char2)
        self.assertFalse(property.residents.get(character=resident).can_manage_places)
        self.call(
            CmdProperty(),
            "/desc New live description",
            caller=self.char2,
        )
        self.assertEqual(self.entry.room.db.desc, "New live description")
        self.assertTrue(BuildAudit.objects.filter(property=property, action="room_edited").exists())
        self.assertFalse(self.char2.check_permstring("Builder"))
        invitation = services.invite(self.char2, property, self.char1)
        pending = self.call(CmdProperty(), "/invitations", caller=self.char1)
        self.assertIn(f"Invitation {invitation.pk}", pending)
        summary = self.call(CmdProperty(), str(property.pk), caller=self.char2)
        self.assertIn("room_edited", summary)

    def test_failed_room_edit_restores_cached_name_and_version(self):
        self.project.refresh_from_db()
        version = self.project.version
        original = self.entry.room.key
        with self.assertRaises(ValidationError):
            services.edit_project(
                self.char2,
                self.project,
                room=self.entry,
                name="Temporary name",
                description="",
                expected_version=version,
            )
        self.project.refresh_from_db()
        self.assertEqual(self.project.version, version)
        self.assertEqual(self.entry.room.key, original)
        with self.assertRaisesMessage(ValidationError, "reserves"):
            services.dig(self.char2, self.project, self.entry, "Unusable room", door="outside", x=1)
        self.assertEqual(self.project.rooms.count(), 1)

    def test_partial_discard_failure_restores_rooms_and_loose_contents(self):
        upper = self.extra()
        loose = create_object(
            "evennia.objects.objects.DefaultObject",
            key="Retained keepsake",
            location=self.entry.room,
        )
        room_id = self.entry.room_id
        with (
            override_settings(BUILDING_SAFE_ROOM=self.room1.pk),
            patch.object(upper.room, "delete", return_value=False),
            self.assertRaisesMessage(ValidationError, "cleanup rolled back"),
        ):
            services.discard(
                self.char2, self.project, services.discard_token(self.char2, self.project)
            )
        self.assertEqual(self.entry.room.pk, room_id)
        self.assertEqual(loose.location, self.entry.room)
        self.assertIn(loose, self.entry.room.contents)
        self.assertTrue(ObjectDB.objects.filter(pk=room_id).exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.state, "draft")

    # One 'in' per room: the generated fallback belongs only to a sole interior.

    def test_sole_interior_entrance_answers_to_in(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            property = self.approve()
        self.assertEqual(
            property.entrance.aliases.all(return_key_and_category=True),
            [(MANAGED_INWARD, GENERATED_DIRECTION_CATEGORY)],
        )
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.entry.room)

    def test_second_approval_strips_in_from_both(self):
        first, second = self.shared()
        self.assertFalse(managed_in(first.entrance))
        self.assertFalse(managed_in(second.entrance))
        self.assertEqual(answering_in(self.room1), [])
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.room1)
        self.char2.execute_cmd("bakery")
        self.assertEqual(self.char2.location, second.entrance.destination)
        self.char2.execute_cmd("out")
        self.char2.execute_cmd("garden home")
        self.assertEqual(self.char2.location, self.entry.room)

    def test_archive_and_restore_toggle_in(self):
        first, second = self.shared()
        lifecycle.archive(self.char1, second, reason="Seasonal closure")
        second.refresh_from_db()
        self.assertTrue(managed_in(first.entrance))
        self.assertFalse(managed_in(second.entrance))
        self.assertNotIn("in", second.archive_data["entrance"]["aliases"])
        lifecycle.restore(self.char1, second, reason="Reopened")
        self.assertFalse(managed_in(first.entrance))
        self.assertFalse(managed_in(second.entrance))
        lifecycle.archive(self.char1, first, reason="Moving out")
        self.assertTrue(managed_in(second.entrance))
        self.assertFalse(managed_in(first.entrance))
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, second.entrance.destination)

    def test_reconcile_is_idempotent(self):
        first, second = self.shared()
        lifecycle.archive(self.char1, second, reason="Seasonal closure")

        def state():
            return sorted(
                ObjectDB.objects.filter(db_tags__db_tagtype="alias").values_list(
                    "pk", "db_tags__db_key", "db_tags__db_category"
                ),
                key=lambda row: tuple(str(value) for value in row),
            )

        before = state()
        self.assertEqual(reconcile_inward([self.room1.pk, self.entry.room_id]), [])
        self.assertEqual(state(), before)
        self.assertTrue(managed_in(first.entrance))

    def test_declared_in_claim_skips_fallback(self):
        staff = create_object(STOCK_EXIT, key="in", location=self.room1, destination=self.room2)
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            property = self.approve()
        self.assertFalse(managed_in(property.entrance))
        self.assertEqual(answering_in(self.room1), [staff])
        staff.delete()
        lifecycle.archive(self.char1, property, reason="Check the doorway")
        lifecycle.restore(self.char1, property, reason="Doorway clear")
        self.assertTrue(managed_in(property.entrance))
        # An entrance's own declared 'in' gets no generated duplicate.
        property.entrance.aliases.add("in")
        lifecycle.archive(self.char1, property, reason="Declare the doorway")
        lifecycle.restore(self.char1, property, reason="Declared")
        self.assertEqual(
            property.entrance.aliases.all(return_key_and_category=True), [("in", None)]
        )

    def test_restore_refuses_alias_clash(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            property = self.approve()
        property.entrance.aliases.add("garden gate")
        lifecycle.archive(self.char1, property, reason="Gate repairs")
        create_object(STOCK_EXIT, key="garden gate", location=self.room1, destination=self.room2)
        with self.assertRaisesMessage(ValidationError, "already in use"):
            lifecycle.restore(self.char1, property, reason="Clash")

    def test_restore_compares_commands_maps_and_stock_exits_expose(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        from evennia_maps.test_exit_tags import MapsTestExit

        with override_settings(
            BASE_EXIT_TYPECLASS=MapsTestExit, MAPS_DIRECTION_OFFSETS={"enter": (0, 0, 0, "in")}
        ):
            property = self.approve()
            self.assertIsInstance(property.entrance, MapsTestExit)
            property.entrance.aliases.add("in")
            lifecycle.archive(self.char1, property, reason="Doorway repairs")
            # A stock 'enter' answers 'enter' only; the Maps entrance's 'in' answers it too.
            create_object(STOCK_EXIT, key="enter", location=self.room1, destination=self.room2)
            with self.assertRaisesMessage(ValidationError, "already in use"):
                lifecycle.restore(self.char1, property, reason="Clash")
        property.refresh_from_db()
        self.assertEqual(property.state, "archived")
        self.assertIsNone(property.entrance.location)

    def test_restore_with_declared_in_takes_over_from_a_sole_fallback(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            first = self.approve()
        first.entrance.aliases.add("in")
        lifecycle.archive(self.char1, first, reason="Renovation")
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            second = self.approve(self.neighbour("bakery"))
        self.assertTrue(managed_in(second.entrance))
        lifecycle.restore(self.char1, first, reason="Renovated")
        self.assertFalse(managed_in(second.entrance))
        self.assertFalse(managed_in(first.entrance))
        self.assertIn("in", first.entrance.aliases.all())
        self.assertEqual(answering_in(self.room1), [first.entrance])

    def test_managed_in_excluded_from_exit_identity(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            property = self.approve()
        self.assertTrue(managed_in(property.entrance))
        self.assertEqual(services._exit_data(property.entrance)["aliases"], [])
        property.entrance.aliases.add("in")
        self.assertEqual(services._exit_data(property.entrance)["aliases"], ["in"])

    def test_legacy_draft_duplicate_in_refused(self):
        upper = self.extra()
        cellar = services.dig(
            self.char2, self.project, self.entry, "Cellar", door="cellar", floor=-1
        )
        for target in (upper, cellar):
            self.project.doors.get(source=self.entry, target=target).exit.aliases.add("in")
        with self.assertRaisesMessage(ValidationError, "already in use"):
            self.submit()

    def test_failed_second_approval_keeps_the_first_in(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            first = self.approve()
        submission = self.neighbour("bakery")
        # Build the command first: an eager rebuild inside the failed transaction
        # would leave it stale (without 'in') after the rollback.
        first.entrance.at_cmdset_get()
        self.assertTrue(first.entrance.cmdset.has_cmdset("ExitCmdSet", must_be_default=True))

        def fail(**kwargs):
            raise ValidationError("Partner write failed")

        signals.property_promoted.connect(fail, weak=False, dispatch_uid="test-inward-rollback")
        try:
            with (
                override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT),
                self.assertRaisesMessage(ValidationError, "Partner write failed"),
            ):
                self.approve(submission)
        finally:
            signals.property_promoted.disconnect(dispatch_uid="test-inward-rollback")
        self.assertTrue(managed_in(first.entrance))
        self.assertIn("in", first.entrance.aliases.all())
        self.assertFalse(ObjectDB.objects.filter(db_location=self.room1, db_key="bakery").exists())
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.entry.room)

    def test_failed_archive_keeps_shared_room_without_in(self):
        from evennia_links.transactions import atomic_objects

        first, second = self.shared()
        # Built commands: an eager rebuild would give first a stale 'in' after rollback.
        for row in (first, second):
            row.entrance.at_cmdset_get()
            self.assertTrue(row.entrance.cmdset.has_cmdset("ExitCmdSet", must_be_default=True))

        @atomic_objects
        def archive_then_fail():
            lifecycle.archive(self.char1, second, reason="Part of a larger plan")
            raise ValidationError("A later step failed")

        with self.assertRaisesMessage(ValidationError, "A later step failed"):
            archive_then_fail()
        self.assertFalse(managed_in(first.entrance))
        self.assertFalse(managed_in(second.entrance))
        self.char2.location = self.room1
        with patch.object(self.char2, "msg") as msg:
            self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.room1)
        self.assertIn("not available", " ".join(str(call) for call in msg.call_args_list))

    def test_second_approval_invalidates_the_built_in_command(self):
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            first = self.approve()
        self.char2.location = self.room1
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.entry.room)
        self.char2.location = self.room1
        self.assertTrue(first.entrance.cmdset.has_cmdset("ExitCmdSet", must_be_default=True))
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            self.approve(self.neighbour("bakery"))
        self.char2.execute_cmd("in")
        self.assertEqual(self.char2.location, self.room1)

    def test_every_interior_set_change_reconciles(self):
        import ast
        import re
        from pathlib import Path

        pattern = re.compile(
            r"Property\.objects\.create\(|entrance\.location = |\b\w*exit\.location = "
            r'|\b(target|property)\.state = "(live|archived)"'
        )
        root = Path(services.__file__).parent
        found = {}
        for module_path in sorted(root.rglob("*.py")):
            relative = module_path.relative_to(root)
            if "migrations" in relative.parts or module_path.name.startswith("test"):
                continue
            source = module_path.read_text()
            lines = source.splitlines()
            functions = [
                node
                for node in ast.parse(source).body
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            ]
            module = ".".join(relative.with_suffix("").parts)
            for number, line in enumerate(lines, start=1):
                if not pattern.search(line):
                    continue
                owner = next(
                    (node for node in functions if node.lineno <= number <= node.end_lineno),
                    None,
                )
                name = f"{module}.{owner.name if owner else '<module>'}"
                found[name] = ast.get_source_segment(source, owner) if owner else line
        self.assertTrue(found)
        self.assertEqual(
            set(found),
            {
                "services.promote",
                "frontier.promote_frontier",
                "lifecycle.archive",
                "lifecycle.restore",
                "frontier_lifecycle.archive",
                "frontier_lifecycle.restore",
            },
        )
        for name, body in found.items():
            self.assertIn("reconcile_inward(", body, name)

    def test_mapped_sole_entrance_stores_no_in_and_legacy_token_is_removed(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps to infer the inward trigger")
        from evennia_maps.models import MapPlane
        from evennia_maps.placement import place_tile
        from evennia_maps.test_exit_tags import built_triggers

        place_tile(self.room1, MapPlane.objects.create(name="Town"), 0, 0)
        maps_exits = {
            "BASE_EXIT_TYPECLASS": "test_exit_tags.MapsTestExit",
            "TYPECLASS_PATHS": ["evennia_maps"],
        }
        with override_settings(**maps_exits):
            first = self.approve()
            self.assertEqual(first.entrance.aliases.all(), [])
            self.assertIn("in", built_triggers(first.entrance))
            # A 0.6 promotion stored the token even where Maps suppresses it.
            first.entrance.aliases.add(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY)
            with self.captureOnCommitCallbacks(execute=True):
                second = self.approve(self.neighbour("bakery"))
            for row in (first, second):
                self.assertFalse(managed_in(row.entrance))
                self.assertNotIn("in", built_triggers(row.entrance))
            with self.captureOnCommitCallbacks(execute=True):
                lifecycle.archive(self.char1, second, reason="Seasonal closure")
            self.assertEqual(first.entrance.aliases.all(), [])
            self.assertIn("in", built_triggers(first.entrance))

    def test_remapped_in_still_occupies_its_compass_port(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps to remap the inward trigger")
        from evennia_maps.models import MapPlane
        from evennia_maps.placement import place_tile

        from . import frontier_lifecycle

        street = MapPlane.objects.create(name="Street")
        place_tile(self.room1, street, 0, 0)
        place_tile(self.room2, street, 0, 1)
        self.room2.db.room_type = "ic"
        self.room2.db.allow_teleport = "public"
        with override_settings(
            BASE_EXIT_TYPECLASS=STOCK_EXIT, MAPS_DIRECTION_OFFSETS={"in": (0, 1, 0, "planar")}
        ):
            property = self.approve()
            self.assertTrue(managed_in(property.entrance))
            with self.assertRaisesMessage(ValidationError, "occupied"):
                frontier_lifecycle.replacement_endpoints(
                    {"source": self.room1.pk, "target": self.room2.pk, "direction": "north"},
                    set(),
                )

    def test_maps_in_synonym_exit_claims_the_room_trigger(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        from evennia_maps.test_exit_tags import MapsTestExit

        create_object(MapsTestExit, key="enter", location=self.room1, destination=self.room2)
        with override_settings(
            BASE_EXIT_TYPECLASS=STOCK_EXIT, MAPS_DIRECTION_OFFSETS={"enter": (0, 0, 0, "in")}
        ):
            property = self.approve()
        self.assertFalse(managed_in(property.entrance))

    def test_maps_remapped_in_group_exit_claims_the_room_trigger(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        from evennia_maps.test_exit_tags import MapsTestExit

        create_object(MapsTestExit, key="north", location=self.room1, destination=self.room2)
        with override_settings(
            BASE_EXIT_TYPECLASS=STOCK_EXIT, MAPS_DIRECTION_OFFSETS={"in": (0, 1, 0, "planar")}
        ):
            property = self.approve()
        self.assertFalse(managed_in(property.entrance))

    def two_entry_doors(self):
        upper = self.extra()
        cellar = services.dig(
            self.char2, self.project, self.entry, "Cellar", door="cellar", floor=-1
        )
        return [
            self.project.doors.get(source=self.entry, target=target) for target in (upper, cellar)
        ]

    def test_maps_in_and_out_synonyms_are_reserved_at_creation(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        first, second = self.two_entry_doors()
        with override_settings(
            MAPS_DIRECTION_OFFSETS={"enter": (0, 0, 0, "in"), "leave": (0, 0, 0, "out")}
        ):
            with self.assertRaisesMessage(ValidationError, "non-compass"):
                services.attach(self.char2, self.project, self.room1, "enter")
            services.set_door_aliases(self.char2, self.project, first, ["in"])
            with self.assertRaisesMessage(ValidationError, "already in use"):
                services.set_door_aliases(self.char2, self.project, second, ["enter"])
            # The entry reserves every out synonym for its departure.
            with self.assertRaisesMessage(ValidationError, "reserves"):
                services.set_door_aliases(self.char2, self.project, second, ["leave"])

    def test_in_synonyms_are_ordinary_names_without_maps(self):
        if apps.is_installed("evennia_maps"):
            self.skipTest("Maps is installed")
        first, second = self.two_entry_doors()
        services.set_door_aliases(self.char2, self.project, first, ["in"])
        services.set_door_aliases(self.char2, self.project, second, ["enter"])
        second.exit.aliases.reset_cache()
        self.assertEqual(second.exit.aliases.all(), ["enter"])
        services.attach(self.char2, self.project, self.room1, "enter")

    def test_o_alias_expands_to_the_out_family_without_maps(self):
        from contextlib import nullcontext

        upper = self.extra()
        # Away from the entry, which reserves the out family for its departure.
        back = self.project.doors.get(source=upper, target=self.entry)
        # Without Maps (also simulated on a Maps host), as 0.6 did, and with Maps.
        for absent in (True, False):
            with (
                self.subTest(maps_absent=absent),
                patch("evennia_building.map_nesting._maps_nesting", return_value=False)
                if absent
                else nullcontext(),
            ):
                self.project.refresh_from_db()
                services.set_door_aliases(self.char2, self.project, back, ["o"])
                back.exit.aliases.reset_cache()
                self.assertEqual(sorted(back.exit.aliases.all()), ["o", "out", "outside"])

    def test_maps_synonyms_count_in_check_names_and_the_reserved_departure(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        from . import doors

        create_object(STOCK_EXIT, key="in", location=self.room1, destination=self.room2)
        synonyms = {"enter": (0, 0, 0, "in"), "leave": (0, 0, 0, "out")}
        # Without the synonyms both names are ordinary.
        doors.check_names(self.room1, "enter")
        services._reserved_departure(self.project, self.entry, "door", ["leave"])
        with override_settings(MAPS_DIRECTION_OFFSETS=synonyms):
            with self.assertRaisesMessage(ValidationError, "already in use"):
                doors.check_names(self.room1, "enter")
            with self.assertRaisesMessage(ValidationError, "reserves"):
                services._reserved_departure(self.project, self.entry, "door", ["leave"])

    def test_moved_foreign_entrance_keeps_its_claim_on_in(self):
        self.room2.db.room_type = "ic"
        self.room2.db.allow_teleport = "public"
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            elsewhere = self.approve(self.neighbour("bakery", anchor=self.room2))
        self.assertTrue(managed_in(elsewhere.entrance))
        # Staff move the entrance; only entrances anchored here are reconciled here.
        elsewhere.entrance.location = self.room1
        with override_settings(BASE_EXIT_TYPECLASS=STOCK_EXIT):
            property = self.approve()
        self.assertFalse(managed_in(property.entrance))
        self.assertEqual(answering_in(self.room1), [elsewhere.entrance])
