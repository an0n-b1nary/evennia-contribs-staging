"""Optional Jobs adapter. Answers identify a Building snapshot, never its content."""

from collections.abc import Mapping

from django.core.exceptions import ValidationError

from evennia_jobs.models import RequestSubmission
from evennia_jobs.review import submit_request
from evennia_jobs.signals import request_approved, request_reviewed, request_withdrawn

from .models import BuildSubmission
from .request_form import FORM, FORM_KEY  # noqa: F401

LEGACY_QUESTION_KEYS = frozenset({"snapshot", "summary", "link"})
CURRENT_QUESTION_KEYS = LEGACY_QUESTION_KEYS | {"category"}
AUTHENTIC_BINDING_ERROR = (
    "This ticket is not bound to an authentic Building snapshot. Review it through Building."
)


def answers_for(submission, *, include_category=True):
    """Build the exact saved answers for the selected Jobs form generation."""
    answers = {
        "snapshot": submission.fingerprint,
        "summary": f"{submission.snapshot['name']} — revision {submission.revision}, {len(submission.snapshot['rooms'])} rooms",
        "link": f"/building/submissions/{submission.pk}/",
    }
    if include_category:
        answers["category"] = submission.category_label
    return answers


def create_request(submission, actor, previous):
    old = (
        RequestSubmission.objects.filter(pk=previous.jobs_submission_id).first()
        if previous and previous.jobs_submission_id
        else None
    )
    revise = old is not None and old.can_revise
    title = old.job.title if revise else submission.snapshot["name"]
    linked = submit_request(
        author=actor,
        form_key=FORM_KEY,
        title=title,
        answers=answers_for(submission),
        job=old.job if revise else None,
        expected_revision=old.revision if revise else None,
        owner="evennia_building",
    )
    submission.jobs_submission_id = linked.pk
    submission.save(update_fields=["jobs_submission_id"])


def _binding(submission):
    if submission.form_key != FORM_KEY:
        return None
    record = BuildSubmission.objects.filter(jobs_submission_id=submission.pk).first()
    if not record or not isinstance(submission.schema, Mapping):
        raise ValidationError(AUTHENTIC_BINDING_ERROR)
    questions = submission.schema.get("questions")
    if not isinstance(questions, list):
        raise ValidationError(AUTHENTIC_BINDING_ERROR)
    keys = []
    for question in questions:
        if not isinstance(question, Mapping):
            raise ValidationError(AUTHENTIC_BINDING_ERROR)
        key = question.get("key")
        if not isinstance(key, str) or not key:
            raise ValidationError(AUTHENTIC_BINDING_ERROR)
        keys.append(key)
    if len(keys) != len(set(keys)):
        raise ValidationError(AUTHENTIC_BINDING_ERROR)
    question_keys = frozenset(keys)
    if question_keys == LEGACY_QUESTION_KEYS:
        include_category = False
    elif question_keys == CURRENT_QUESTION_KEYS:
        include_category = True
    else:
        raise ValidationError(AUTHENTIC_BINDING_ERROR)
    if (
        submission.schema.get("owner") != "evennia_building"
        or submission.job.author_id != record.project.owner_id
        or submission.answers != answers_for(record, include_category=include_category)
    ):
        raise ValidationError(AUTHENTIC_BINDING_ERROR)
    return record


def approved(sender, submission, decision, **kwargs):
    _binding(submission)


def reviewed(sender, submission, decision, **kwargs):
    record = _binding(submission)
    if record:
        from .services import _record_review

        _record_review(record, decision.reviewer, decision.outcome, decision.reason)


def withdrawn(sender, submission, withdrawal, **kwargs):
    record = _binding(submission)
    if record:
        from .services import _record_review

        _record_review(record, withdrawal.actor, "withdrawn", withdrawal.reason)


def connect():
    request_approved.connect(approved, dispatch_uid="building.jobs.approved", weak=False)
    request_reviewed.connect(reviewed, dispatch_uid="building.jobs.reviewed", weak=False)
    request_withdrawn.connect(withdrawn, dispatch_uid="building.jobs.withdrawn", weak=False)
