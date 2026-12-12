"""Quota changes serialize across projects owned by the same character."""

from django.apps import apps
from django.core.exceptions import ValidationError
from django.test import TransactionTestCase, override_settings
from evennia.objects.models import ObjectDB
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaTestMixin

from evennia_links.test_transactions import committed_race, requires_file_backed_db

from . import attachments, collaboration, frontier, frontier_lifecycle, lifecycle, services
from .map_nesting import GENERATED_DIRECTION_CATEGORY, MANAGED_INWARD
from .models import BuildProject, BuildReview, Frontier, Property
from .request_form import FORM, FORM_KEY


@requires_file_backed_db
@override_settings(BUILDING_REVEALED=True, BUILDING_PROJECT_LIMIT=2)
class TestQuotaRace(EvenniaTestMixin, TransactionTestCase):
    def test_two_new_projects_cannot_exceed_owner_quota(self):
        services.new_project(self.char2, "Existing proposal")
        with self.assertRaisesMessage(ValidationError, "open-project"):
            committed_race(
                lambda: services.new_project(self.char2, "Winning proposal"),
                lambda: services.new_project(self.char2, "Losing proposal"),
            )
        self.assertEqual(BuildProject.objects.filter(owner=self.char2).count(), 2)


@requires_file_backed_db
@override_settings(
    BUILDING_REVEALED=True,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    BUILDING_REUSE_ACKNOWLEDGEMENT="Race acknowledgement",
)
class TestApartmentRaces(EvenniaTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.tenant = create_object(self.character_typeclass, key="Race tenant")
        self.room1.db.room_type = "ic"
        parent = services.new_project(self.char2, "Race parent")
        services.attach(self.char2, parent, self.room1, "parent")
        parent.refresh_from_db()
        submission = services.submit(
            self.char2,
            parent,
            expected_version=parent.version,
            acknowledgement="Race acknowledgement",
        )
        services.review(
            self.char1,
            submission,
            expected_revision=1,
            outcome="approved",
            reason="Parent approved",
        )
        self.parent = Property.objects.get(promotion=submission)
        project = services.new_project(self.tenant, "Race apartment")
        services.attach(self.tenant, project, parent.rooms.get(entry=True).room, "apartment")
        project.refresh_from_db()
        self.consent = attachments.request_consent(
            self.tenant, project, expected_version=project.version
        )
        attachments.answer_consent(
            self.char2, self.consent, action="grant", acknowledgement=self.consent.wording
        )
        self.submission = services.submit(
            self.tenant,
            project,
            expected_version=project.version,
            acknowledgement="Race acknowledgement",
        )

    def approve(self):
        return services.review(
            self.char1,
            self.submission,
            expected_revision=1,
            outcome="approved",
            reason="Race reviewed",
        )

    def revoke(self):
        return attachments.answer_consent(self.char2, self.consent, action="revoke")

    def test_revoke_commits_first_blocks_approval(self):
        with self.assertRaisesMessage(ValidationError, "consent"):
            committed_race(self.revoke, self.approve)
        self.assertFalse(Property.objects.filter(promotion=self.submission).exists())
        self.assertFalse(BuildReview.objects.filter(submission=self.submission).exists())

    def test_approval_commits_first_blocks_revoke(self):
        with self.assertRaises(ValidationError):
            committed_race(self.approve, self.revoke)
        self.assertEqual(Property.objects.filter(promotion=self.submission).count(), 1)
        self.consent.refresh_from_db()
        self.assertEqual(self.consent.state, "consumed")

    def test_parent_archive_commits_first_blocks_promotion(self):
        with self.assertRaisesMessage(ValidationError, "unavailable"):
            committed_race(
                lambda: lifecycle.archive(
                    self.char1, self.parent, reason="Archive before apartment approval"
                ),
                self.approve,
            )
        self.assertFalse(Property.objects.filter(promotion=self.submission).exists())

    def test_promotion_commits_first_blocks_stranding_archive(self):
        with self.assertRaisesMessage(ValidationError, "strand"):
            committed_race(
                self.approve,
                lambda: lifecycle.archive(self.char1, self.parent, reason="Parent archive race"),
            )
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.state, "live")


@requires_file_backed_db
@override_settings(
    BUILDING_REVEALED=True,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    BUILDING_REUSE_ACKNOWLEDGEMENT="Race acknowledgement",
)
class TestFrontierRaces(EvenniaTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.author = create_object(self.character_typeclass, key="Race author")
        self.room1.db.room_type = "ic"
        self.room1.db.allow_teleport = "public"
        for exit in self.room1.exits:
            exit.delete()
        if apps.is_installed("evennia_maps"):
            from evennia_maps.models import MapPlane, RoomTile
            from evennia_maps.placement import place_tile

            RoomTile.objects.filter(room=self.room1).delete()
            plane = MapPlane.objects.create(name="Race frontier", zstack="race-frontier")
            place_tile(self.room1, plane, 0, 0, actor=self.char1)
        self.project = services.new_project(self.char2, "Race frontier", kind="frontier")
        services.attach(self.char2, self.project, self.room1, "east")
        invitation = collaboration.invite(self.char2, self.project, self.author)
        collaboration.answer(self.author, invitation)
        self.project.refresh_from_db()
        self.receipt = collaboration.acknowledge(
            self.author,
            self.project,
            role="contributor",
            expected_version=self.project.version,
            expected_fingerprint=services.fingerprint(services.snapshot(self.project)),
            acknowledgement="Race acknowledgement",
        )
        self.submission = self.submit(self.project)

    def submit(self, project):
        project.refresh_from_db()
        submission = services.submit(
            project.owner,
            project,
            expected_version=project.version,
            acknowledgement="Race acknowledgement",
        )
        if not apps.is_installed("evennia_maps"):
            frontier.approve_geometry(
                self.char1, submission, expected_revision=1, reason="Manual geometry"
            )
        return submission

    def approve(self, submission=None):
        submission = submission or self.submission
        return services.review(
            self.char1,
            submission,
            expected_revision=1,
            outcome="approved",
            reason="Whole frontier reviewed",
        )

    def test_contributor_revoke_commits_first_blocks_approval(self):
        with self.assertRaisesMessage(ValidationError, "acknowledge"):
            committed_race(lambda: collaboration.revoke(self.author, self.receipt), self.approve)
        self.assertFalse(Frontier.objects.filter(promotion=self.submission).exists())
        self.assertFalse(BuildReview.objects.filter(submission=self.submission).exists())

    def test_approval_commits_first_consumes_contributor_receipt(self):
        with self.assertRaises(ValidationError):
            committed_race(self.approve, lambda: collaboration.revoke(self.author, self.receipt))
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.state, "consumed")
        self.assertTrue(Frontier.objects.filter(promotion=self.submission).exists())

    def child(self):
        self.approve()
        parent = Frontier.objects.get(promotion=self.submission)
        project = services.new_project(self.author, "Race dependent frontier", kind="frontier")
        services.attach(self.author, project, self.project.rooms.get(entry=True).room, "north")
        return parent, self.submit(project)

    def test_anchor_retirement_commits_first_blocks_promotion(self):
        parent, child = self.child()
        with self.assertRaises(ValidationError):
            committed_race(
                lambda: frontier_lifecycle.archive(self.char1, parent, reason="Retired anchor"),
                lambda: self.approve(child),
            )
        self.assertFalse(Frontier.objects.filter(promotion=child).exists())

    def test_child_promotion_commits_first_blocks_stranding_retirement(self):
        parent, child = self.child()
        with self.assertRaisesMessage(ValidationError, "strand"):
            committed_race(
                lambda: self.approve(child),
                lambda: frontier_lifecycle.archive(
                    self.char1, parent, reason="Cannot strand child"
                ),
            )
        parent.refresh_from_db()
        self.assertEqual(parent.state, "live")


@requires_file_backed_db
@override_settings(
    BUILDING_REVEALED=True,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    BUILDING_REUSE_ACKNOWLEDGEMENT="Race acknowledgement",
    # Stock exits keep the stored fallback 'in' whatever the host's exit class is.
    BASE_EXIT_TYPECLASS="evennia.objects.objects.DefaultExit",
)
class TestSharedAnchorRaces(EvenniaTestMixin, TransactionTestCase):
    """End-state checks: a stale interior count would leave the wrong 'in' behind."""

    def setUp(self):
        super().setUp()
        self.room1.db.room_type = "ic"
        self.room1.db.allow_teleport = "public"

    def submission(self, entrance):
        owner = create_object(self.character_typeclass, key=f"{entrance} owner")
        project = services.new_project(owner, f"{entrance} race")
        services.attach(owner, project, self.room1, entrance)
        project.refresh_from_db()
        return services.submit(
            owner,
            project,
            expected_version=project.version,
            acknowledgement="Race acknowledgement",
        )

    def approve(self, submission):
        services.review(
            self.char1,
            submission,
            expected_revision=1,
            outcome="approved",
            reason="Race reviewed",
        )
        return Property.objects.get(promotion=submission)

    def managed(self, property):
        return ObjectDB.objects.filter(
            pk=Property.objects.get(pk=property.pk).entrance_id,
            db_tags__db_key=MANAGED_INWARD,
            db_tags__db_category=GENERATED_DIRECTION_CATEGORY,
        ).exists()

    def archive(self, property):
        return lambda: lifecycle.archive(
            self.char1, Property.objects.get(pk=property.pk), reason="Race archive"
        )

    def restore(self, property):
        return lambda: lifecycle.restore(
            self.char1, Property.objects.get(pk=property.pk), reason="Race restore"
        )

    def archive_and_restore(self, archive_first):
        returning = self.approve(self.submission("returning home"))
        lifecycle.archive(self.char1, returning, reason="Seasonal closure")
        leaving = self.approve(self.submission("leaving home"))
        self.assertTrue(self.managed(leaving))
        archive, restore = self.archive(leaving), self.restore(returning)
        committed_race(*((archive, restore) if archive_first else (restore, archive)))
        self.assertEqual(Property.objects.get(pk=leaving.pk).state, "archived")
        self.assertEqual(Property.objects.get(pk=returning.pk).state, "live")
        self.assertFalse(self.managed(leaving))
        self.assertTrue(self.managed(returning))

    def test_archive_commits_first_then_restore_takes_the_in(self):
        self.archive_and_restore(archive_first=True)

    def test_restore_commits_first_then_archive_returns_the_in(self):
        self.archive_and_restore(archive_first=False)

    def test_approval_commits_first_then_archive_returns_the_in(self):
        existing = self.approve(self.submission("existing home"))
        self.assertTrue(self.managed(existing))
        pending = self.submission("new home")
        committed_race(lambda: self.approve(pending), self.archive(existing))
        added = Property.objects.get(promotion=pending)
        self.assertEqual(Property.objects.get(pk=existing.pk).state, "archived")
        self.assertFalse(self.managed(existing))
        self.assertTrue(self.managed(added))

    def test_archive_commits_first_then_stale_approval_is_refused(self):
        existing = self.approve(self.submission("existing home"))
        pending = self.submission("new home")
        # The anchor's door count is part of the candidate, so it is now stale.
        with self.assertRaisesMessage(ValidationError, "changed"):
            committed_race(self.archive(existing), lambda: self.approve(pending))
        self.assertFalse(Property.objects.filter(promotion=pending).exists())
        self.assertFalse(self.managed(existing))
