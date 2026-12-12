# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Exercise the data migration on populated receipts, archives and pending reviews."""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from evennia.objects.models import ObjectDB
from evennia.utils.create import create_object
from evennia.utils.test_resources import EvenniaTest

from . import attachments, collaboration, doors, lifecycle, map_nesting, services
from .map_nesting import GENERATED_DIRECTION_CATEGORY, MANAGED_INWARD
from .models import AttachmentAgreement, BuildSubmission, Property
from .request_form import FORM, FORM_KEY
from .tests import managed_in


def reset_object_caches():
    """Historical models bypass Evennia's idmapper; refresh what a new process would read."""
    for obj in ObjectDB.get_all_cached_instances():
        obj.__dict__.update(ObjectDB.objects.filter(pk=obj.pk).values("db_key").get())
        obj._state.fields_cache.clear()
        obj.attributes.reset_cache()
        obj.aliases.reset_cache()
        obj.tags.reset_cache()


class UpgradeHelpers:
    """Submit and approve through the real services, as a player and staff would."""

    def submit(self, actor, project):
        project.refresh_from_db()
        return services.submit(
            actor,
            project,
            expected_version=project.version,
            acknowledgement=collaboration.wording("contributor"),
        )

    def approve(self, actor, project):
        submission = self.submit(actor, project)
        services.review(
            self.char1,
            submission,
            expected_revision=submission.revision,
            outcome="approved",
            reason="Reviewed",
        )
        return Property.objects.get(promotion=submission)


@override_settings(
    BUILDING_REVEALED=True,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    LINKS_ROOM_PERMISSION="evennia_building.access.room_permission",
    LINKS_ROOM_OWNER="evennia_building.access.owner_of",
)
class DestinationDoorUpgradeTests(UpgradeHelpers, EvenniaTest):
    """Run the frozen migration with historical models against real legacy data."""

    def test_populated_upgrade_preserves_passage_archives_and_jobs_review(self):
        self.room1.db.room_type = "ic"
        self.room1.db.allow_teleport = "public"
        self.room1.key = "Market Street"
        project = services.new_project(self.char2, "Parent Home")
        entry = project.rooms.get(entry=True)
        hall = services.dig(
            self.char2, project, entry, "Passage Hall", door="inside", back="out", x=1
        )
        services.attach(self.char2, project, self.room1, "Parent Home")
        parent = self.approve(self.char2, project)
        # Reproduce the 0.3 boundary names before creating its agreements.
        parent.entrance.aliases.clear()
        parent.departure.attributes.remove(doors.FOLLOW)
        parent.departure.aliases.clear()
        parent.departure.key = "outside"
        tenant = create_object("evennia.objects.objects.DefaultCharacter", key="Apartment Owner")
        child_project = services.new_project(tenant, "Child Home")
        services.attach(tenant, child_project, hall.room, "Child Home")
        child_project.refresh_from_db()
        consent = attachments.request_consent(
            tenant, child_project, expected_version=child_project.version
        )
        attachments.answer_consent(
            self.char2, consent, action="grant", acknowledgement=consent.wording
        )
        child = self.approve(tenant, child_project)
        child.entrance.aliases.clear()
        child.departure.attributes.remove(doors.FOLLOW)
        child.departure.aliases.clear()
        child.departure.key = "outside"
        lifecycle.archive(self.char1, parent, reason="Temporary closure", include_children=True)

        pending = services.new_project(self.char2, "Pending Home")
        pending_entry = pending.rooms.get(entry=True)
        services.dig(self.char2, pending, pending_entry, "Kitchen", door="inside", back="out", y=1)
        self.room2.db.room_type = "ic"
        self.room2.db.allow_teleport = "public"
        services.attach(self.char2, pending, self.room2, "Pending Home")
        submission = self.submit(self.char2, pending)
        previous_fingerprint = submission.fingerprint
        ids = set(ObjectDB.objects.values_list("pk", flat=True))
        historical = MigrationExecutor(connection).loader.project_state().apps
        migration = import_module("evennia_building.migrations.0005_destination_door_names")
        # RunPython performs data writes only; its schema editor is not entered
        # because EvenniaTest already owns the surrounding SQLite transaction.
        migration.destination_door_names(historical, connection.schema_editor())
        # Historical models bypass Evennia's idmapper. A deployed upgrade
        # starts a fresh process; mirror that by refreshing scalar cache data.
        reset_object_caches()
        self.assertEqual(set(ObjectDB.objects.values_list("pk", flat=True)), ids)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(parent.departure.key, "Market Street")
        self.assertEqual(set(parent.departure.aliases.all()), {"out", "o", "outside"})
        self.assertIn("in", parent.entrance.aliases.all())
        self.assertEqual(project.doors.get(target=hall).exit.key, "Passage Hall")
        self.assertEqual(
            doors.canonical(services._exit_data(parent.entrance)),
            doors.canonical({**parent.archive_data["entrance"], "source": None}),
        )
        self.assertEqual(
            doors.canonical(services._exit_data(parent.departure)),
            doors.canonical(parent.archive_data["departure"]),
        )
        lifecycle.restore(self.char1, parent, reason="Reopen parent")
        lifecycle.restore(self.char1, child, reason="Reopen child")
        agreement = AttachmentAgreement.objects.get(child=child)
        self.assertTrue(attachments.route_valid(agreement))
        self.room1.key = "Market Square"
        self.assertEqual(parent.departure.key, "Market Square")
        self.assertTrue(attachments.route_valid(agreement))
        submission = BuildSubmission.objects.get(pk=submission.pk)
        self.assertNotEqual(submission.fingerprint, previous_fingerprint)
        if apps.is_installed("evennia_jobs"):
            from evennia_jobs.models import RequestSubmission

            from .jobs import _binding

            self.assertEqual(
                _binding(RequestSubmission.objects.get(pk=submission.jobs_submission_id)),
                submission,
            )
        services.review(
            self.char1,
            submission,
            expected_revision=submission.revision,
            outcome="approved",
            reason="Approve upgraded pending proposal",
        )
        self.assertTrue(Property.objects.filter(promotion=submission).exists())


def legacy_exit_data(exit):
    """Building 0.6.0's _exit_data, verbatim: it stored every alias, generated ones too."""
    actual = (
        ObjectDB.objects.filter(pk=exit.pk)
        .values("db_key", "db_location_id", "db_destination_id", "db_lock_storage")
        .get()
    )
    data = {
        "id": exit.pk,
        "name": actual["db_key"],
        "source": actual["db_location_id"],
        "target": actual["db_destination_id"],
        "locks": actual["db_lock_storage"],
        "aliases": sorted(exit.db_tags.filter(db_tagtype="alias").values_list("db_key", flat=True)),
    }
    if exit.attributes.get(doors.FOLLOW):
        data["follows"] = actual["db_destination_id"]
    return data


def legacy_reconcile(anchor_ids):
    """Building 0.6.0 promotion: every entrance kept the generated 'in'."""
    for property in Property.objects.filter(anchor_id__in=list(anchor_ids)).exclude(entrance=None):
        property.entrance.aliases.add(MANAGED_INWARD, category=GENERATED_DIRECTION_CATEGORY)
    return []


@override_settings(
    BUILDING_REVEALED=True,
    JOBS_REQUEST_FORMS={FORM_KEY: FORM},
    LINKS_ROOM_PERMISSION="evennia_building.access.room_permission",
    LINKS_ROOM_OWNER="evennia_building.access.owner_of",
    # Stock exits store the fallback 'in' whatever the host's exit class is.
    BASE_EXIT_TYPECLASS="evennia.objects.objects.DefaultExit",
)
class InwardTriggerUpgradeTests(UpgradeHelpers, EvenniaTest):
    """Run 0007 with historical models against a populated 0.6 world."""

    def owner(self, key):
        return create_object("evennia.objects.objects.DefaultCharacter", key=key)

    def home(self, owner, anchor, entrance):
        project = services.new_project(owner, f"{entrance} project")
        services.attach(owner, project, anchor, entrance)
        return self.approve(owner, project)

    def apartment_project(self, tenant, anchor, entrance):
        project = services.new_project(tenant, f"{entrance} project")
        services.attach(tenant, project, anchor, entrance)
        project.refresh_from_db()
        consent = attachments.request_consent(tenant, project, expected_version=project.version)
        attachments.answer_consent(
            self.char2, consent, action="grant", acknowledgement=consent.wording
        )
        return project

    def build_legacy_world(self):
        for room in (self.room1, self.room2):
            room.db.room_type = "ic"
            room.db.allow_teleport = "public"
        self.room1.key = "Market Street"
        self.side = create_object(
            "evennia.objects.objects.DefaultRoom", key="Side Street", nohome=True
        )
        self.side.db.room_type = "ic"
        self.side.db.allow_teleport = "public"
        # A parent home at room1 whose entrance also declares 'in' (the #331 state).
        project = services.new_project(self.char2, "Parent Home")
        entry = project.rooms.get(entry=True)
        hall = services.dig(self.char2, project, entry, "Passage Hall", door="hall", x=1)
        self.bedroom = services.dig(self.char2, project, hall, "Bedroom", door="bedroom", x=2)
        services.attach(self.char2, project, self.room1, "parent home")
        self.parent = self.approve(self.char2, project)
        self.parent.entrance.aliases.add("in")
        tenant = self.owner("Apartment Owner")
        self.child = self.approve(tenant, self.apartment_project(tenant, hall.room, "child home"))
        self.agreement = AttachmentAgreement.objects.get(child=self.child)
        self.neighbour = self.home(self.owner("Neighbour"), self.room1, "neighbour home")
        # A pending apartment whose consent and submission route through the parent.
        second_tenant = self.owner("Second Tenant")
        pending = self.apartment_project(second_tenant, self.bedroom.room, "bedroom flat")
        self.pending = self.submit(second_tenant, pending)
        # Two homes sharing room2, and a home beside a staff 'in' at the side street.
        self.shared = [
            self.home(self.owner("First Sharer"), self.room2, "first shared"),
            self.home(self.owner("Second Sharer"), self.room2, "second shared"),
        ]
        create_object(
            "evennia.objects.objects.DefaultExit",
            key="in",
            location=self.side,
            destination=self.room2,
        )
        self.claimed = self.home(self.owner("Side Owner"), self.side, "side home")
        lifecycle.archive(self.char1, self.parent, reason="Repairs", include_children=True)

    def records(self):
        """Every stored value 0007 may rewrite, plus every alias membership."""
        from .models import (
            AttachmentConsent,
            BuildAudit,
            EnvironmentApproval,
            Frontier,
            FrontierConnection,
            GeometryApproval,
            PassageChange,
            ProjectAgreement,
        )

        result = [
            sorted(
                ObjectDB.objects.filter(db_tags__db_tagtype="alias").values_list(
                    "pk", "db_tags__db_key", "db_tags__db_category"
                ),
                key=lambda row: tuple(str(value) for value in row),
            )
        ]
        for model, fields in (
            (BuildSubmission, ("snapshot", "fingerprint")),
            (AttachmentConsent, ("candidate", "fingerprint")),
            (ProjectAgreement, ("candidate", "fingerprint")),
            (AttachmentAgreement, ("route",)),
            (PassageChange, ("route", "previous_route")),
            (Property, ("archive_data", "provenance")),
            (Frontier, ("archive_data", "provenance")),
            (FrontierConnection, ("data",)),
            (BuildAudit, ("data",)),
            (EnvironmentApproval, ("fingerprint",)),
            (GeometryApproval, ("fingerprint",)),
        ):
            result.append(list(model.objects.order_by("pk").values_list("pk", *fields)))
        if apps.is_installed("evennia_jobs"):
            from evennia_jobs.models import RequestSubmission

            result.append(
                list(RequestSubmission.objects.order_by("pk").values_list("pk", "answers"))
            )
        return result

    def migrate(self):
        historical = MigrationExecutor(connection).loader.project_state().apps
        migration = import_module("evennia_building.migrations.0007_single_inward_trigger")
        migration.single_inward_trigger(historical, connection.schema_editor())
        reset_object_caches()

    def test_upgrade_keeps_in_only_on_sole_interiors_and_rebinds_records(self):
        with (
            patch.object(services, "_exit_data", legacy_exit_data),
            patch.object(map_nesting, "reconcile_inward", legacy_reconcile),
            patch.object(lifecycle, "reconcile_inward", legacy_reconcile),
        ):
            self.build_legacy_world()
        for row in (self.parent, self.child):
            row.refresh_from_db()
        self.assertEqual(self.parent.archive_data["entrance"]["aliases"], ["in", "in"])
        self.assertEqual(self.agreement.route["entrance"]["aliases"], ["in", "in"])
        self.assertEqual(self.child.archive_data["entrance"]["aliases"], ["in"])
        old_fingerprint = self.pending.fingerprint

        self.migrate()
        upgraded = self.records()
        self.migrate()
        self.assertEqual(self.records(), upgraded)

        for row in (self.parent, self.child, self.neighbour, self.claimed, *self.shared):
            row.refresh_from_db()
        self.agreement.refresh_from_db()
        # Tags: shared, claimed and archived entrances lose it; the sole live home keeps it.
        self.assertTrue(managed_in(self.neighbour.entrance))
        for row in (self.parent, self.child, self.claimed, *self.shared):
            self.assertFalse(managed_in(row.entrance))
        self.assertEqual(
            self.parent.entrance.aliases.all(return_key_and_category=True), [("in", None)]
        )
        # JSON: only undeclared generated 'in' records lose it.
        self.assertEqual(self.parent.archive_data["entrance"]["aliases"], ["in"])
        self.assertEqual(self.agreement.route["entrance"]["aliases"], ["in"])
        self.assertEqual(self.child.archive_data["entrance"]["aliases"], [])
        self.assertEqual(self.child.archive_data["route"]["entrance"]["aliases"], ["in"])
        pending = BuildSubmission.objects.get(pk=self.pending.pk)
        self.assertEqual(pending.snapshot["attachment"]["route"]["entrance"]["aliases"], ["in"])
        self.assertNotEqual(pending.fingerprint, old_fingerprint)
        self.assertEqual(services.fingerprint(pending.snapshot), pending.fingerprint)
        consent = pending.project.consents.get()
        self.assertEqual(services.fingerprint(consent.candidate), consent.fingerprint)
        if apps.is_installed("evennia_jobs"):
            from evennia_jobs.models import RequestSubmission

            from .jobs import _binding

            self.assertEqual(
                _binding(RequestSubmission.objects.get(pk=pending.jobs_submission_id)), pending
            )

        # The upgraded world restores, passes and promotes under 0.7 rules.
        lifecycle.restore(self.char1, self.parent, reason="Reopen parent")
        lifecycle.restore(self.char1, self.child, reason="Reopen apartment")
        self.assertFalse(managed_in(self.neighbour.entrance))
        self.assertFalse(managed_in(self.parent.entrance))
        self.assertTrue(attachments.route_valid(self.agreement))
        services.review(
            self.char1,
            pending,
            expected_revision=pending.revision,
            outcome="approved",
            reason="Approve upgraded pending apartment",
        )
        self.assertTrue(Property.objects.filter(promotion=pending).exists())

    def legacy_patches(self):
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch.object(services, "_exit_data", legacy_exit_data))
        stack.enter_context(patch.object(map_nesting, "reconcile_inward", legacy_reconcile))
        stack.enter_context(patch.object(lifecycle, "reconcile_inward", legacy_reconcile))
        return stack

    def open_street(self):
        self.room1.db.room_type = "ic"
        self.room1.db.allow_teleport = "public"

    def test_upgrade_keeps_evidence_of_a_staff_edit_to_an_archived_entrance(self):
        self.open_street()
        with self.legacy_patches():
            home = self.home(self.owner("Edited Owner"), self.room1, "edited home")
            home.entrance.aliases.add("in")
            lifecycle.archive(self.char1, home, reason="Repairs")
        home.refresh_from_db()
        self.assertEqual(home.archive_data["entrance"]["aliases"], ["in", "in"])
        # While it is archived, staff remove the declared 'in'; restore must notice.
        home.entrance.aliases.remove("in")
        with self.assertRaisesMessage(ValidationError, "preserved connection changed"):
            lifecycle.restore(self.char1, home, reason="Before upgrade")

        self.migrate()
        home.refresh_from_db()
        # Only the generated 'in' the exit still carries is Building's to drop.
        self.assertEqual(home.archive_data["entrance"]["aliases"], ["in"])
        with self.assertRaisesMessage(ValidationError, "preserved connection changed"):
            lifecycle.restore(self.char1, home, reason="After upgrade")

    def test_upgrade_rebinds_jobs_answers_while_jobs_is_disabled(self):
        if not apps.is_installed("evennia_jobs"):
            self.skipTest("Requires Jobs ticket rows")
        from evennia_jobs.models import RequestSubmission

        from .jobs import _binding

        with self.legacy_patches():
            self.build_legacy_world()
        old_fingerprint = self.pending.fingerprint

        historical = MigrationExecutor(connection).loader.project_state().apps

        class JobsDisabled:
            """The upgrade's app registry while Jobs is out of INSTALLED_APPS."""

            def is_installed(self, label):
                return label != "evennia_jobs" and historical.is_installed(label)

            def get_model(self, app_label, model_name=None):
                if app_label.split(".")[0] == "evennia_jobs":
                    raise LookupError("No installed app with label 'evennia_jobs'.")
                return historical.get_model(app_label, model_name)

        migration = import_module("evennia_building.migrations.0007_single_inward_trigger")
        migration.single_inward_trigger(JobsDisabled(), connection.schema_editor())
        reset_object_caches()

        pending = BuildSubmission.objects.get(pk=self.pending.pk)
        self.assertNotEqual(pending.fingerprint, old_fingerprint)
        # When Jobs returns, the ticket is still bound to its rewritten snapshot.
        self.assertEqual(
            _binding(RequestSubmission.objects.get(pk=pending.jobs_submission_id)), pending
        )

    def test_post_migrate_applies_maps_synonym_claims(self):
        if not apps.is_installed("evennia_maps"):
            self.skipTest("Requires Maps direction synonyms")
        from evennia_maps.test_exit_tags import MapsTestExit

        self.open_street()
        with self.legacy_patches():
            home = self.home(self.owner("Lone Owner"), self.room1, "lone home")
        create_object(MapsTestExit, key="enter", location=self.room1, destination=self.room2)
        upgrade = MigrationExecutor(connection).loader.get_migration(*map_nesting.UPGRADE_MIGRATION)
        with override_settings(MAPS_DIRECTION_OFFSETS={"enter": (0, 0, 0, "in")}):
            self.migrate()
            # The frozen migration sees only a literal 'in', so it keeps the token.
            self.assertTrue(managed_in(home.entrance))
            # A later migrate run that doesn't apply 0007 leaves aliases alone.
            map_nesting.reconcile_after_upgrade(None, plan=[])
            self.assertTrue(managed_in(home.entrance))
            map_nesting.reconcile_after_upgrade(None, plan=[(upgrade, False)])
            self.assertFalse(managed_in(home.entrance))
