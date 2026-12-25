# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""The shared staff queue: what counts as open, held or awaiting a decision."""

from copy import deepcopy
from unittest.mock import patch

from django.test import RequestFactory, override_settings
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaCommandTest

from evennia_jobs import queues
from evennia_jobs.commands import CmdJobs
from evennia_jobs.models import Job, JobPriority, RequestOutcome
from evennia_jobs.review import review_request, submit_request, withdraw_request
from evennia_jobs.test_requests import ANSWERS, FORMS
from evennia_jobs.views import JobAllView, JobListView

TWO_FORMS = deepcopy(FORMS) | {"other": {"label": "Other", "questions": [("name", "Name")]}}


@override_settings(JOBS_REQUEST_FORMS=TWO_FORMS)
class TestPendingRequests(EvenniaCommandTest):
    def submit(self, **kwargs):
        return submit_request(
            author=self.char2, form_key="build", title="Library", answers=ANSWERS, **kwargs
        )

    def review(self, submission, outcome):
        return review_request(
            job=submission.job,
            reviewer=self.char1,
            outcome=outcome,
            reason="Read.",
            expected_revision=submission.revision,
        )

    def test_only_the_latest_revision_counts(self):
        first = self.submit()
        self.review(first, RequestOutcome.CHANGES_REQUESTED)
        self.assertEqual(queues.pending_request_count(), 0)
        second = self.submit(job=first.job, expected_revision=1)
        self.assertEqual(list(queues.pending_requests()), [second])

    def test_an_undecided_older_revision_is_not_waiting(self):
        first = self.submit()
        decision = self.review(first, RequestOutcome.CHANGES_REQUESTED)
        second = self.submit(job=first.job, expected_revision=1)
        decision.delete()
        self.assertEqual(list(queues.pending_requests()), [second])
        self.review(second, RequestOutcome.APPROVED)
        self.assertEqual(queues.pending_request_count(), 0)

    def test_decided_withdrawn_and_closed_requests_are_not_waiting(self):
        self.review(self.submit(), RequestOutcome.DECLINED)
        withdraw_request(job=self.submit().job, author=self.char2, expected_revision=1)
        self.submit().job.close()
        Job.create_job("request", self.char2, "Plain", "Not a form")
        self.assertEqual(queues.pending_request_count(), 0)

    def test_form_key_narrows_the_list(self):
        self.submit()
        other = submit_request(
            author=self.char2, form_key="other", title="Other", answers={"name": "A name"}
        )
        self.assertEqual(list(queues.pending_requests("other")), [other])
        self.assertEqual(queues.pending_request_count(), 2)


class TestOpenJobs(EvenniaCommandTest):
    def job(self, title, *, assignee=None, priority=JobPriority.NORMAL):
        job = Job.create_job("request", self.char2, title, "Details")
        job.priority = priority
        if assignee:
            job.assignee, job.assignee_name = assignee, assignee.key
        job.save()
        return job

    def test_page_and_command_list_exactly_the_open_tickets(self):
        normal = self.job("Normal")
        urgent = self.job("Urgent", priority=JobPriority.URGENT)
        self.job("Finished").close()
        self.assertEqual(list(queues.open_jobs()), [urgent, normal])
        self.assertEqual(queues.open_count(), 2)

        request = RequestFactory().get("/jobs/all/")
        request.user = self.account
        for view_class in (JobAllView, JobListView):
            view = view_class()
            view.setup(request)
            with patch("evennia_jobs.views.is_staff_user", return_value=True):
                self.assertEqual(list(view.get_queryset()), [urgent, normal])

        output = self.call(CmdJobs(), "", caller=self.char1)
        self.assertLess(output.index("Urgent"), output.index("Normal"))
        self.assertNotIn("Finished", output)

    def test_a_deleted_assignee_leaves_the_ticket_unassigned(self):
        helper = create_object(self.character_typeclass, key="Helper", location=self.room1)
        self.job("Never held")
        self.job("Held", assignee=self.char1)
        self.job("Held by a deleted character", assignee=helper)
        self.assertEqual(queues.unassigned_count(), 1)
        helper.delete()
        self.assertEqual(queues.unassigned_count(), 2)

    def test_assigned_count_is_for_one_character(self):
        self.job("Mine", assignee=self.char1)
        self.job("Mine, closed", assignee=self.char1).close()
        self.job("Theirs", assignee=self.char2)
        self.assertEqual(queues.assigned_count(self.char1), 1)
        self.assertIsNone(queues.assigned_count(None))
