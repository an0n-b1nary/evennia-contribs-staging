# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""
Tests for evennia_lore.

Covers models, bridges, commands, trickle engine, the web pages (rendered
for real), and API privacy.

This module doubles as a **test URLconf** (see ``urlpatterns`` below). Cases
that reverse a URL or render a template opt in with
``@override_settings(ROOT_URLCONF=__name__)``. The default URLconf mounts
*only* this contrib's routes — the realistic install where a game runs lore
without evennia_regions/scenes/plots — so the outbound partner links have to
degrade rather than raise. ``PartnerRoutesUrlConf`` is the other half of that
pair, for cases that want the links present.

Run:
    evennia test --settings test_lore_settings.py evennia_lore
"""

import unittest
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.server.inputfuncs import text as typed_text
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest
from evennia.web.urls import urlpatterns as evennia_default_urlpatterns

from evennia_lore import queues
from evennia_lore.commands import CmdForget, CmdHint, CmdInvestigate, CmdLore, CmdShare
from evennia_lore.integrations import maps as maps_overlays
from evennia_lore.models import (
    LoreAcquisition,
    LoreEntry,
    LoreRegionLink,
    LoreSceneLink,
    LoreTag,
    LoreVersion,
    PlotLoreLink,
    StoryLoreLink,
)
from evennia_lore.selection import _build_pool, _lean_matches, select_passive_lore
from evennia_lore.views import (
    LoreApprovalQueueView,
    LoreCompendiumView,
    LoreCreateView,
    LoreDetailView,
    LoreEditView,
    LoreLeanView,
    LoreListView,
    LoreVersionDiffView,
    LoreVersionHistoryView,
)

# ---------------------------------------------------------------------------
# Test URLconfs (see the module docstring)
# ---------------------------------------------------------------------------


def _stub_page(request, pk):
    """Stand-in for a partner contrib's detail page."""
    return HttpResponse(f"stub {pk}")


# evennia_lore mounts its routes without a namespace, exactly as its urls.py
# documents. Evennia's own routes come along because website/base.html — which
# every lore template extends — reverses "index" and the account routes.
urlpatterns = [
    path("lore/", include("evennia_lore.urls")),
    *evennia_default_urlpatterns,
]


class PartnerRoutesUrlConf:
    """
    ROOT_URLCONF stand-in that also mounts region/scene/plot detail routes.

    Django resolves a ROOT_URLCONF that is not a string by reading
    ``urlpatterns`` straight off the object, so a bare class is enough — and
    it keeps the partner routes out of this module's own ``urlpatterns``,
    where their presence would hide the degradation the default case proves.
    """

    urlpatterns = [  # noqa: RUF012
        path("lore/", include("evennia_lore.urls")),
        path("regions/<int:pk>/", _stub_page, name="region-detail"),
        path("scenes/<int:pk>/", _stub_page, name="scene-detail"),
        path("plots/<int:pk>/", _stub_page, name="plot-detail"),
        *evennia_default_urlpatterns,
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_entry(title="Test Lore", author=None, body="", summary="", privacy=None):
    return LoreEntry.create_entry(
        title=title, author=author, body=body, summary=summary, privacy=privacy
    )


def _make_tag(name="Magic", is_major=False):
    return LoreTag.objects.create(name=name, is_major=is_major)


def _room_context_provider(session):
    """Module-level provider for exercising the LORE_SESSION_CONTEXT_PROVIDER seam.

    Returns the session's room as room_id (what a real game's provider does for
    the room-weighting path), with no region/thread context.
    """
    room = getattr(session, "room", None)
    return {"room_id": room.pk if room else None, "region_id": None, "thread_ids": set()}


# ---------------------------------------------------------------------------
# LoreTag model
# ---------------------------------------------------------------------------


class TestLoreTag(EvenniaTest):
    def test_create_tag(self):
        tag = _make_tag("History", is_major=True)
        self.assertEqual(tag.name, "History")
        self.assertTrue(tag.is_major)

    def test_str(self):
        tag = _make_tag("Lore", is_major=False)
        self.assertIn("Minor", str(tag))
        self.assertIn("Lore", str(tag))


# ---------------------------------------------------------------------------
# LoreEntry model
# ---------------------------------------------------------------------------


class TestLoreEntryFactory(EvenniaTest):
    def test_entry_number_starts_at_one(self):
        e = _make_entry(author=self.char1)
        self.assertEqual(e.entry_number, 1)

    def test_entry_number_increments(self):
        e1 = _make_entry("First", author=self.char1)
        e2 = _make_entry("Second", author=self.char1)
        self.assertEqual(e1.entry_number, 1)
        self.assertEqual(e2.entry_number, 2)

    @override_settings(LORE_REQUIRE_APPROVAL=False)
    def test_default_status_is_published(self):
        e = _make_entry(author=self.char1)
        self.assertEqual(e.status, LoreEntry.Status.PUBLISHED)

    @override_settings(LORE_REQUIRE_APPROVAL=True)
    def test_require_approval_status_is_submitted(self):
        e = _make_entry(author=self.char1)
        self.assertEqual(e.status, LoreEntry.Status.SUBMITTED)

    def test_author_name_denormalized(self):
        e = _make_entry(author=self.char1)
        self.assertEqual(e.author_name, self.char1.key)

    def test_create_entry_collision_hardened(self):
        """Entry factory retries on duplicate entry_number (mirrors Job.create_job)."""
        real_create = LoreEntry.objects.create
        state = {"raised": False}

        def flaky_create(*args, **kwargs):
            if not state["raised"]:
                state["raised"] = True
                raise IntegrityError("simulated duplicate entry_number")
            return real_create(*args, **kwargs)

        with patch.object(LoreEntry.objects, "create", side_effect=flaky_create):
            e = LoreEntry.create_entry(title="Racy", author=self.char1, body="x")

        self.assertTrue(state["raised"])
        self.assertEqual(e.entry_number, 1)

    def test_create_entry_raises_after_exhausting_retries(self):
        with (
            patch.object(LoreEntry.objects, "create", side_effect=IntegrityError("always fails")),
            self.assertRaises(IntegrityError),
        ):
            LoreEntry.create_entry(title="Doomed", author=self.char1, body="x")


class TestLoreEntryLifecycle(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(author=self.char1)

    def test_publish_transitions_status(self):
        self.entry.status = LoreEntry.Status.SUBMITTED
        self.entry.save()
        self.entry.publish(reviewed_by=self.char1)
        self.assertEqual(self.entry.status, LoreEntry.Status.PUBLISHED)

    def test_reject_soft_archives(self):
        self.entry.status = LoreEntry.Status.SUBMITTED
        self.entry.save()
        self.entry.reject(reviewed_by=self.char1, editor=self.char1)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.status, LoreEntry.Status.REJECTED)
        self.assertTrue(self.entry.is_archived)

    def test_flag_and_unflag(self):
        self.entry.flag(flagged_by=self.char1, reason="Inaccurate")
        self.assertTrue(self.entry.is_flagged)
        self.entry.unflag()
        self.assertFalse(self.entry.is_flagged)

    def test_edit_body_creates_version(self):
        self.entry.body = "old body"
        self.entry.save()
        self.entry.edit_body("new body", editor=self.char1)
        self.assertEqual(LoreVersion.objects.filter(parent=self.entry).count(), 1)
        self.assertEqual(self.entry.body, "new body")

    def test_is_accessible_to_public(self):
        self.assertTrue(self.entry.is_accessible_to(self.char2))

    def test_is_accessible_to_restricted_without_acquisition(self):
        self.entry.privacy = LoreEntry.Privacy.RESTRICTED
        self.entry.save()
        self.assertFalse(self.entry.is_accessible_to(self.char2))

    def test_is_accessible_to_restricted_with_acquisition(self):
        self.entry.privacy = LoreEntry.Privacy.RESTRICTED
        self.entry.save()
        LoreAcquisition.objects.create(
            entry=self.entry, character=self.char2, character_name=self.char2.key
        )
        self.assertTrue(self.entry.is_accessible_to(self.char2))

    def test_is_in_passive_pool(self):
        self.assertTrue(self.entry.is_in_passive_pool())

    def test_restricted_not_in_passive_pool(self):
        self.entry.privacy = LoreEntry.Privacy.RESTRICTED
        self.entry.save()
        self.assertFalse(self.entry.is_in_passive_pool())


# ---------------------------------------------------------------------------
# Bridge models
# ---------------------------------------------------------------------------


class TestLoreAcquisition(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(author=self.char1)

    def test_create_acquisition(self):
        acq = LoreAcquisition.objects.create(
            entry=self.entry, character=self.char2, character_name=self.char2.key
        )
        self.assertEqual(acq.source, LoreAcquisition.Source.PASSIVE)

    def test_unique_entry_character(self):
        LoreAcquisition.objects.create(
            entry=self.entry, character=self.char2, character_name=self.char2.key
        )
        with (
            transaction.atomic(),
            self.assertRaises(IntegrityError),
        ):
            LoreAcquisition.objects.create(
                entry=self.entry, character=self.char2, character_name=self.char2.key
            )

    def test_session_id_survives_entry_cascade(self):
        """Acquisition rows survive LoreEntry deletion (session_id stays as int)."""
        acq = LoreAcquisition.objects.create(
            entry=self.entry,
            character=self.char2,
            character_name=self.char2.key,
            session_id=42,
        )
        pk = acq.pk
        self.entry.delete()
        self.assertFalse(LoreAcquisition.objects.filter(pk=pk).exists())


class TestPlotLoreLink(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(author=self.char1)

    def test_create_and_str(self):
        link = PlotLoreLink.objects.create(thread_id=99, entry=self.entry)
        self.assertEqual(link.thread_id, 99)
        self.assertIn("99", str(link))

    def test_unique_thread_entry(self):
        PlotLoreLink.objects.create(thread_id=1, entry=self.entry)
        with (
            transaction.atomic(),
            self.assertRaises(IntegrityError),
        ):
            PlotLoreLink.objects.create(thread_id=1, entry=self.entry)


class TestLoreSceneLink(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(author=self.char1)

    def test_create_and_str(self):
        link = LoreSceneLink.objects.create(entry=self.entry, scene_id=55)
        self.assertEqual(link.scene_id, 55)
        self.assertIn("55", str(link))

    def test_entry_cascade_deletes_link(self):
        link = LoreSceneLink.objects.create(entry=self.entry, scene_id=55)
        self.entry.delete()
        self.assertFalse(LoreSceneLink.objects.filter(pk=link.pk).exists())


class TestLoreRegionLink(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(author=self.char1)

    def test_create_and_str(self):
        link = LoreRegionLink.objects.create(entry=self.entry, region_id=7)
        self.assertEqual(link.region_id, 7)
        self.assertIn("7", str(link))


# ---------------------------------------------------------------------------
# Trickle engine (_build_pool / select_passive_lore)
# ---------------------------------------------------------------------------


class TestBuildPool(EvenniaTest):
    def _session(self, room=None):
        from evennia_rptracker.models import RPSession

        return RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=room,
            room_name=room.key if room else "",
            status=RPSession.Status.COMPLETED,
        )

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_empty_pool_no_entries(self):
        session = self._session()
        self.assertEqual(_build_pool(self.char1, session), [])

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_major_tag_gives_weight_2(self):
        entry = _make_entry("Tagged", author=self.char1)
        tag = _make_tag("Magic", is_major=True)
        entry.tags.add(tag)
        session = self._session()
        pool = _build_pool(self.char1, session)
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0][1], 2)

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_owned_entries_excluded(self):
        entry = _make_entry("Known", author=self.char1)
        entry.tags.add(_make_tag("Tag"))
        LoreAcquisition.objects.create(
            entry=entry, character=self.char1, character_name=self.char1.key
        )
        session = self._session()
        pool = _build_pool(self.char1, session)
        self.assertEqual(pool, [])

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_restricted_entries_excluded(self):
        entry = _make_entry("Secret", author=self.char1, privacy=LoreEntry.Privacy.RESTRICTED)
        entry.tags.add(_make_tag("Tag"))
        session = self._session()
        pool = _build_pool(self.char1, session)
        self.assertEqual(pool, [])

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER="evennia_lore.tests._room_context_provider")
    def test_room_weight_5_via_provider_seam(self):
        """The configured provider is resolved + called end-to-end (settings seam).

        Exercises the real LORE_SESSION_CONTEXT_PROVIDER path: _resolve_context
        imports the dotted callable, invokes it with the session, and the room_id
        it returns drives the room-weighting branch (+5).
        """
        entry = _make_entry("Room Lore", author=self.char1)
        entry.rooms.add(self.room1)
        session = self._session(room=self.room1)
        pool = _build_pool(self.char1, session)
        self.assertEqual(pool[0][1], 5)

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER="evennia_lore.nonexistent.provider")
    def test_provider_resolution_failure_degrades_to_tag_only(self):
        """A broken provider path must not raise — context falls back to empty."""
        entry = _make_entry("Tag Only", author=self.char1)
        entry.rooms.add(self.room1)  # room signal would add +5 if provider worked
        entry.tags.add(_make_tag("Topic"))
        session = self._session()
        pool = _build_pool(self.char1, session)
        # Provider failed → no room_id → only the tag weight (1) applies.
        self.assertEqual(pool[0][1], 1)

    @override_settings(
        LORE_SESSION_CONTEXT_PROVIDER=None,
        LORE_PASSIVE_LEAN_MULTIPLIER=Decimal("2.0"),
    )
    def test_lean_multiplier_applied(self):
        entry = _make_entry("Tag Lean Entry", author=self.char1)
        tag = _make_tag("History", is_major=False)
        entry.tags.add(tag)
        self.char1.db.lore_lean_type = "tag"
        self.char1.db.lore_lean_value = "History"
        session = self._session()
        pool = _build_pool(self.char1, session)
        # base weight = 1 (minor tag), multiplied by 2 = 2
        self.assertEqual(pool[0][1], 2)


@unittest.skipUnless(apps.is_installed("evennia_plots"), "evennia-plots not installed")
class TestPlotLean(EvenniaTest):
    """A plot lean matches entries linked to that plot.

    ``+investigate/plot`` stores the plot number; the web lean form stores
    whatever was typed, a number or part of the plot's name.
    """

    def setUp(self):
        super().setUp()
        from evennia_plots.models import PlotThread

        # Offset plot numbers from pks so a pk/number mix-up can't pass.
        PlotThread.objects.create(plot_number=40, name="Offset")
        self.plot = PlotThread.create_thread(name="The Drowned Bell", creator=self.char1)
        self.linked = _make_entry("Bell Lore", author=self.char1)
        self.unlinked = _make_entry("Other Lore", author=self.char1)
        PlotLoreLink.objects.create(thread_id=self.plot.pk, entry=self.linked)

    def test_plot_number_from_the_command(self):
        self.assertNotEqual(self.plot.plot_number, self.plot.pk)
        self.assertTrue(_lean_matches(self.linked, "plot", self.plot.plot_number))
        self.assertFalse(_lean_matches(self.unlinked, "plot", self.plot.plot_number))

    def test_number_typed_into_the_web_form(self):
        self.assertTrue(_lean_matches(self.linked, "plot", f"#{self.plot.plot_number}"))
        self.assertTrue(_lean_matches(self.linked, "plot", str(self.plot.plot_number)))

    def test_part_of_the_name(self):
        self.assertTrue(_lean_matches(self.linked, "plot", "drowned"))
        self.assertFalse(_lean_matches(self.unlinked, "plot", "drowned"))
        self.assertFalse(_lean_matches(self.linked, "plot", "Lantern"))

    def test_blank_value_matches_nothing(self):
        self.assertFalse(_lean_matches(self.linked, "plot", "  "))

    @override_settings(
        LORE_SESSION_CONTEXT_PROVIDER=None,
        LORE_PASSIVE_LEAN_MULTIPLIER=Decimal("2.0"),
    )
    def test_lean_multiplier_applied_to_plot_lore(self):
        from evennia_rptracker.models import RPSession

        self.linked.tags.add(_make_tag("History"))
        self.char1.db.lore_lean_type = "plot"
        self.char1.db.lore_lean_value = self.plot.plot_number
        session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            status=RPSession.Status.COMPLETED,
        )
        pool = dict(_build_pool(self.char1, session))
        # base weight = 1 (minor tag), multiplied by 2 = 2
        self.assertEqual(pool[self.linked], 2)


class TestPlotLeanWithoutPlots(EvenniaTest):
    @override_settings(LORE_PLOTS_APP_LABEL="not_an_installed_app")
    def test_missing_plots_app_matches_nothing(self):
        entry = _make_entry("Lore", author=self.char1)
        self.assertFalse(_lean_matches(entry, "plot", 3))
        self.assertFalse(_lean_matches(entry, "plot", "bell"))


class TestSelectPassiveLore(EvenniaTest):
    def _session(self):
        from evennia_rptracker.models import RPSession

        return RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.COMPLETED,
        )

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_returns_none_when_pool_empty(self):
        session = self._session()
        result = select_passive_lore(self.char1, session)
        self.assertIsNone(result)

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None, LORE_PASSIVE_WEEKLY_CEILING=3)
    def test_ceiling_blocks_acquisition(self):
        for i in range(3):
            e = _make_entry(f"Old {i}", author=self.char1)
            LoreAcquisition.objects.create(
                entry=e,
                character=self.char1,
                character_name=self.char1.key,
                source=LoreAcquisition.Source.PASSIVE,
            )
        eligible = _make_entry("New", author=self.char1)
        eligible.tags.add(LoreTag.objects.create(name="AnTag"))
        session = self._session()
        result = select_passive_lore(self.char1, session)
        self.assertIsNone(result)

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=None)
    def test_creates_acquisition_and_fires_signal(self):
        entry = _make_entry("Discoverable", author=self.char1)
        entry.tags.add(_make_tag("Topic"))
        session = self._session()
        fired = []
        from evennia_lore.signals import lore_acquired

        def handler(sender, acquisition, character, entry, **kwargs):
            fired.append(entry)

        lore_acquired.connect(handler)
        try:
            with patch("random.choices", return_value=[entry]):
                result = select_passive_lore(self.char1, session)
        finally:
            lore_acquired.disconnect(handler)

        self.assertEqual(result, entry)
        self.assertEqual(len(fired), 1)
        acq = LoreAcquisition.objects.get(entry=entry, character=self.char1)
        self.assertEqual(acq.source, LoreAcquisition.Source.PASSIVE)
        self.assertEqual(acq.session_id, session.pk)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


class TestCmdLoreStaffLock(EvenniaCommandTest):
    """LORE_STAFF_LOCK is honored by the commands' is_staff() helper."""

    def test_default_staff_check_allows_char1(self):
        from evennia_lore.commands import is_staff

        self.assertTrue(is_staff(self.char1))

    def test_default_staff_check_blocks_char2(self):
        from evennia_lore.commands import is_staff

        self.assertFalse(is_staff(self.char2))


class TestCmdLoreBrowse(EvenniaCommandTest):
    def test_bare_browse_empty(self):
        result = self.call(CmdLore(), "", caller=self.char1)
        self.assertIn("empty", result.lower())

    def test_bare_browse_shows_entries(self):
        _make_entry("Visible Lore", author=self.char1)
        result = self.call(CmdLore(), "", caller=self.char1)
        self.assertIn("Visible Lore", result)

    def browse(self):
        """Open the list as char1, who is given the test session."""
        if not self.session.puppet:
            self.account.puppet_object(self.session, self.char1)
        return self.call(CmdLore(), "", caller=self.char1)

    def type(self, line):
        """Send *line* the way a client does, so the pager's letters are parsed."""
        with patch.object(self.char1, "msg") as msg:
            typed_text(self.session, line)
        shown = [call.kwargs.get("text") or call.args[0] for call in msg.call_args_list]
        return "\n".join(text[0] if isinstance(text, tuple) else text for text in shown)

    def test_browse_shows_ten_at_a_time(self):
        for number in range(12):
            _make_entry(f"Chapter {number:02}", author=self.char1)
        # Drafts and entries awaiting approval stay out of the list and its count.
        LoreEntry.objects.filter(title="Chapter 00").update(status=LoreEntry.Status.DRAFT)
        first = self.browse()
        self.assertIn("== Lore Compendium == (11 entries)", first)
        self.assertIn("-----", first)
        self.assertIn("Chapter 11", first)
        self.assertIn("Chapter 02", first)
        self.assertNotIn("Chapter 01", first)
        self.assertIn("+lore/read #N", first)
        self.assertNotIn("+lore <page#>", first)
        last = self.type("n")
        self.assertIn("Chapter 01", last)
        self.assertNotIn("Chapter 02", last)
        self.assertIn("Page 2 of 2.", last)
        self.assertIsNone(self.char1.ndb._more)

    def test_browse_for_a_screen_reader(self):
        for number in range(11):
            _make_entry(f"Chapter {number:02}", author=self.char1)
        with patch("evennia_links.game_paging.uses_screenreader", return_value=True):
            first = self.browse()
        self.assertTrue(first.startswith("Lore Compendium: 11 entries"), first)
        self.assertNotIn("---", first)
        self.assertNotIn("==", first)
        self.assertIn("Page 1 of 2. Type n for next", first)
        last = self.type("n")
        self.assertIn("Chapter 00", last)
        self.assertNotIn("---", last)
        self.assertTrue(last.endswith("Page 2 of 2."), last)

    def test_an_argument_explains_how_to_browse_and_read(self):
        _make_entry("Visible Lore", author=self.char1)
        for args in (" 5", " Visible", " #1"):
            with self.subTest(args=args):
                result = self.call(CmdLore(), args, caller=self.char1)
                for command in ("+lore to browse", "+lore/read <id>", "+lore/search <term>"):
                    self.assertIn(command, result)
                self.assertNotIn("Visible Lore", result)


class TestCmdLoreSubmitAndRead(EvenniaCommandTest):
    def test_scene_link_resolves_public_number_but_stores_primary_key(self):
        entry = _make_entry("Linked", author=self.char1)
        scene_model = MagicMock()
        scene_model.objects.get.return_value = SimpleNamespace(pk=55, scene_number=9001)
        command = CmdLore()
        command.caller = self.char1
        with patch("evennia_lore.commands._get_model", return_value=scene_model):
            command._do_link_scene(f"#{entry.entry_number}", "9001")
        scene_model.objects.get.assert_called_once_with(scene_number=9001)
        self.assertEqual(LoreSceneLink.objects.get(entry=entry).scene_id, 55)

    def test_submit_inline_via_editor_save(self):
        """Simulate what start_new_edit callback does on save."""
        from evennia_lore.commands import _lore_submit_save

        self.char1.db.links_editing_context = {"create_context": {"title": "My Entry"}}
        _lore_submit_save(self.char1, "Full body content.")
        entry = LoreEntry.objects.get(title="My Entry")
        self.assertEqual(entry.body, "Full body content.")
        self.assertEqual(entry.author, self.char1)

    def test_read_existing(self):
        entry = _make_entry("Readable", author=self.char1, body="Body text here.")
        result = self.call(CmdLore(), f"/read #{entry.entry_number}", caller=self.char1)
        self.assertIn("Readable", result)
        self.assertIn("Body text here.", result)

    def test_read_restricted_shows_stub(self):
        entry = _make_entry(
            "Restricted", author=self.char1, body="Secret.", privacy=LoreEntry.Privacy.RESTRICTED
        )
        result = self.call(CmdLore(), f"/read #{entry.entry_number}", caller=self.char2)
        self.assertIn("RESTRICTED", result)
        self.assertNotIn("Secret.", result)


class TestCmdLoreApproveReject(EvenniaCommandTest):
    def test_approve_publishes_submitted_entry(self):
        from django.test import override_settings

        with override_settings(LORE_REQUIRE_APPROVAL=True):
            entry = _make_entry("Pending", author=self.char2)
        self.call(CmdLore(), f"/approve #{entry.entry_number}", caller=self.char1)
        entry.refresh_from_db()
        self.assertEqual(entry.status, LoreEntry.Status.PUBLISHED)

    def test_non_staff_cannot_approve(self):
        from django.test import override_settings

        with override_settings(LORE_REQUIRE_APPROVAL=True):
            entry = _make_entry("Pending2", author=self.char1)
        result = self.call(CmdLore(), f"/approve #{entry.entry_number}", caller=self.char2)
        self.assertIn("staff", result)


class TestCmdLoreQueue(EvenniaCommandTest):
    def test_queue_lists_leftover_submissions_with_approval_off(self):
        with override_settings(LORE_REQUIRE_APPROVAL=True):
            _make_entry("Leftover submission", author=self.char2)
        with override_settings(LORE_REQUIRE_APPROVAL=False):
            entry = _make_entry("Please affirm", author=self.char2)
            entry.request_affirmation(requested_by=self.char2)
            result = self.call(CmdLore(), "/queue", caller=self.char1)
        self.assertIn("Leftover submission", result)
        self.assertIn("Please affirm", result)


class TestCmdShare(EvenniaCommandTest):
    def test_share_creates_acquisition(self):
        entry = _make_entry("Shareable", author=self.char1)
        # char1 (staff) shares directly
        self.call(CmdShare(), f"#{entry.entry_number}={self.char2.key}", caller=self.char1)
        self.assertTrue(
            LoreAcquisition.objects.filter(
                entry=entry,
                character=self.char2,
                source=LoreAcquisition.Source.SHARED,
            ).exists()
        )


class TestCmdForget(EvenniaCommandTest):
    def test_forget_removes_acquisition(self):
        entry = _make_entry("Forgettable", author=self.char1)
        LoreAcquisition.objects.create(
            entry=entry, character=self.char2, character_name=self.char2.key
        )
        self.call(CmdForget(), f"#{entry.entry_number}", caller=self.char2)
        self.assertFalse(LoreAcquisition.objects.filter(entry=entry, character=self.char2).exists())


class TestCmdInvestigate(EvenniaCommandTest):
    def test_clear_lean(self):
        self.char1.db.lore_lean_type = "tag"
        self.char1.db.lore_lean_value = "Magic"
        self.call(CmdInvestigate(), "/clear", caller=self.char1)
        self.assertIsNone(self.char1.db.lore_lean_type)

    def test_tag_lean_sets_attributes(self):
        _make_tag("Alchemy")
        self.call(CmdInvestigate(), "/tag Alchemy", caller=self.char1)
        self.assertEqual(self.char1.db.lore_lean_type, "tag")
        self.assertEqual(self.char1.db.lore_lean_value, "Alchemy")

    def test_entry_lean_sets_number(self):
        entry = _make_entry("The Codex", author=self.char1)
        self.call(CmdInvestigate(), f"/entry #{entry.entry_number}", caller=self.char1)
        self.assertEqual(self.char1.db.lore_lean_type, "entry")
        self.assertEqual(self.char1.db.lore_lean_value, entry.entry_number)


@unittest.skipUnless(apps.is_installed("evennia_plots"), "requires evennia_plots")
class TestInvestigatePlot(EvenniaCommandTest):
    """A plot lean can only name a plot the character may view."""

    def _plot(self, name, creator, **kwargs):
        plot = apps.get_model("evennia_plots", "PlotThread").create_thread(name, creator, **kwargs)
        plot.activate()
        return plot

    def _lean(self):
        return self.char2.db.lore_lean_type, self.char2.db.lore_lean_value

    def test_a_hidden_plot_reads_as_missing_and_keeps_the_lean(self):
        self.char2.db.lore_lean_type = "tag"
        self.char2.db.lore_lean_value = "Magic"
        hidden = self._plot("The Veiled Lamp", self.char1, privacy="private").plot_number
        for number in (hidden, hidden + 50):
            with self.subTest(number=number):
                output = self.call(CmdInvestigate(), f"/plot #{number}", caller=self.char2)
                self.assertEqual(output, f"No plot #{number} found.")
                self.assertEqual(self._lean(), ("tag", "Magic"))

    def test_any_viewable_plot_can_be_a_lean(self):
        concluded = self._plot("Concluded", self.char1)
        type(concluded).objects.filter(pk=concluded.pk).update(status="concluded")
        for plot in (
            concluded,
            self._plot("By invitation", self.char1, privacy="invite_only"),
            self._plot("My own", self.char2, privacy="private"),
        ):
            with self.subTest(plot=plot.name):
                output = self.call(
                    CmdInvestigate(), f"/plot #{plot.plot_number}", caller=self.char2
                )
                self.assertIn(f"#{plot.plot_number} {plot.name}", output)
                self.assertEqual(self._lean(), ("plot", plot.plot_number))


@unittest.skipUnless(apps.is_installed("evennia_plots"), "requires evennia_plots")
class TestLorePlotLinks(EvenniaCommandTest):
    """``+lore/plot`` says why it refuses, hides private plots and writes nothing."""

    def setUp(self):
        super().setUp()
        # Offset plot numbers from pks so a pk/number mix-up can't pass.
        apps.get_model("evennia_plots", "PlotThread").objects.create(plot_number=40, name="Offset")
        self.entry = _make_entry("The Bell", author=self.char2)

    def _plot(self, name, privacy="public"):
        PlotThread = apps.get_model("evennia_plots", "PlotThread")
        plot = PlotThread.create_thread(name, self.char1, privacy=privacy)
        plot.activate()
        return plot

    def _set(self, row, **values):
        type(row).objects.filter(pk=row.pk).update(**values)

    def _link(self, ref, entry=None):
        number = (entry or self.entry).entry_number
        return self.call(CmdLore(), f"/plot #{number}=#{ref}", caller=self.char2)

    def _snapshot(self):
        plots = apps.get_app_config("evennia_plots")
        return (
            PlotLoreLink.objects.count(),
            StoryLoreLink.objects.count(),
            plots.get_model("PlotActivity").objects.count(),
            plots.get_model("PlotNoticeReceipt").objects.count(),
            dict(plots.get_model("PlotThread").objects.values_list("pk", "last_activity_at")),
        )

    def _assert_refused(self, ref, reply):
        """Refused twice with *reply*, leaving no trace either time."""
        before = self._snapshot()
        for _ in range(2):
            self.assertEqual(self._link(ref), reply)
        self.assertEqual(self._snapshot(), before)

    def test_public_plot_links_and_others_say_why_not(self):
        public = self._plot("Open Tide")
        invite = self._plot("By Invitation", "invite_only")
        concluded = self._plot("Long Over")
        self._set(concluded, status="concluded")
        private = self._plot("The Veiled Lamp", "private")
        for plot in (invite, concluded):
            with self.subTest(plot=plot.name):
                n = plot.plot_number
                self._assert_refused(n, f"You don't have permission to link content to #{n}.")
        for n in (private.plot_number, 999):
            with self.subTest(number=n):
                self._assert_refused(n, f"No plot #{n} found.")
        invite.invited_characters.add(self.char2)
        for plot in (public, invite):
            self.assertIn("Linked entry", self._link(plot.plot_number))
        self.assertCountEqual(
            PlotLoreLink.objects.values_list("thread_id", flat=True), [public.pk, invite.pk]
        )

    def test_thread_refusals_name_the_thread_only_when_the_plot_is_visible(self):
        from evennia_plots.threads import add_thread

        public, concluded = self._plot("Open Tide"), self._plot("Long Over")
        private = self._plot("The Veiled Lamp", "private")
        opened = add_thread(public, self.char1, "Who rang it?")
        requested = add_thread(public, self.char1, "Who paid?")
        self._set(requested, status="requested")
        ended = add_thread(concluded, self.char1, "Who left?")
        self._set(concluded, status="concluded")
        hidden = add_thread(private, self.char1, "Who hid?")
        n = public.plot_number
        # int() refuses more than 4,300 digits.
        for ref in (requested.ref[1:], f"{n}.99", f"{n}.{'9' * 4301}"):
            with self.subTest(ref=ref[:12]):
                self._assert_refused(ref, f"No thread #{ref} found.")
        self._assert_refused(hidden.ref[1:], f"No plot #{private.plot_number} found.")
        self._assert_refused(
            ended.ref[1:], f"You don't have permission to link content to {ended.ref}."
        )
        self.assertIn("Linked entry", self._link(opened.ref[1:]))
        self.assertEqual(StoryLoreLink.objects.get().story_thread_id, opened.pk)

    def test_a_change_before_the_write_is_refused_with_the_current_reason(self):
        from evennia_lore import plot_links

        write = plot_links.create_link
        for case, on_plot, values, reply in (
            ("private", True, {"privacy": "private"}, "No plot #{plot} found."),
            (
                "concluded",
                True,
                {"status": "concluded"},
                "You don't have permission to link content to #{plot}.",
            ),
            ("archived entry", False, {"is_archived": True}, "No lore entry #{entry} found."),
            (
                "new author",
                False,
                {"author": self.char1},
                "Only the entry author (or staff) can link plots.",
            ),
        ):
            with self.subTest(case=case):
                plot = self._plot(f"Plot for {case}")
                entry = _make_entry(f"Entry for {case}", author=self.char2)

                def change_then_write(*args, row=plot if on_plot else entry, values=values):
                    self._set(row, **values)
                    return write(*args)

                with patch.object(plot_links, "create_link", change_then_write):
                    output = self._link(plot.plot_number, entry)
                self.assertEqual(
                    output, reply.format(plot=plot.plot_number, entry=entry.entry_number)
                )
                self.assertFalse(PlotLoreLink.objects.exists())

    def test_a_refusal_with_no_current_reason_still_answers(self):
        from django.core.exceptions import PermissionDenied

        from evennia_lore import plot_links

        plot = self._plot("Open Tide")
        with patch.object(plot_links, "create_link", side_effect=PermissionDenied):
            self.assertEqual(self._link(plot.plot_number), "Nothing was linked. Try again.")
        self.assertFalse(PlotLoreLink.objects.exists())

    def test_an_existing_link_survives_a_later_refusal(self):
        plot = self._plot("Open Tide")
        n = plot.plot_number
        self.assertIn("Linked entry", self._link(n))
        self.assertIn("already linked", self._link(n))
        self._set(plot, privacy="private")
        self._assert_refused(n, f"No plot #{n} found.")
        self._set(plot, privacy="public", status="concluded")
        self._assert_refused(n, f"You don't have permission to link content to #{n}.")
        self.assertEqual(PlotLoreLink.objects.get().thread_id, plot.pk)


@override_settings(LORE_PLOTS_APP_LABEL="not_an_installed_app")
class TestPlotCommandsWithoutPlots(EvenniaCommandTest):
    def test_a_plot_lean_reads_as_missing_and_keeps_the_lean(self):
        self.char2.db.lore_lean_type = "tag"
        self.char2.db.lore_lean_value = "Magic"
        output = self.call(CmdInvestigate(), "/plot #3", caller=self.char2)
        self.assertEqual(output, "No plot #3 found.")
        self.assertEqual(self.char2.db.lore_lean_type, "tag")
        self.assertEqual(self.char2.db.lore_lean_value, "Magic")

    def test_linking_names_the_missing_partner(self):
        entry = _make_entry("The Bell", author=self.char2)
        for ref in ("#3", "#3.1"):
            with self.subTest(ref=ref):
                output = self.call(
                    CmdLore(), f"/plot #{entry.entry_number}={ref}", caller=self.char2
                )
                self.assertEqual(output, "Plot linking requires an installed Plots partner.")
        self.assertFalse(PlotLoreLink.objects.exists())
        self.assertFalse(StoryLoreLink.objects.exists())


class TestCmdHint(EvenniaCommandTest):
    def _entry(self, title, *tags):
        entry = _make_entry(title, author=self.char1, privacy=LoreEntry.Privacy.RESTRICTED)
        entry.rooms.add(self.room1)
        entry.tags.add(*tags)
        return entry

    def test_topic_matches_a_whole_tag_name_once(self):
        self._entry("Fallen Arch", _make_tag("Ruin", is_major=True), _make_tag("RUIN"))
        self._entry("Old Keep", _make_tag("Ruins of Old", is_major=True))
        self._entry("North Light", _make_tag("Étoile"))
        output = self.call(CmdHint(), "ruin", caller=self.char2)
        self.assertEqual(output.count("Fallen Arch"), 1)
        self.assertNotIn("Old Keep", output)
        # SQLite folds case for ASCII only, so the topic must reach it as typed.
        self.assertIn("North Light", self.call(CmdHint(), "Étoile", caller=self.char2))


# ---------------------------------------------------------------------------
# API privacy (serializer-level)
# ---------------------------------------------------------------------------


class TestLoreAPIPrivacy(EvenniaTest):
    def setUp(self):
        super().setUp()
        self.restricted = _make_entry(
            "Secret", author=self.char1, privacy=LoreEntry.Privacy.RESTRICTED, body="classified"
        )

    def _make_request(self, is_staff_val=False):
        req = MagicMock()
        req.user.is_authenticated = True
        req.user.locks.check_lockstring.return_value = is_staff_val
        return req

    def test_restricted_body_hidden_from_non_staff(self):
        from evennia_lore.api.serializers import LoreEntrySerializer

        req = self._make_request(is_staff_val=False)
        # No acquisition for char2 → body should be None
        req.user.get_all_puppets.return_value = [self.char2]
        req.user.account = req.user
        data = LoreEntrySerializer(self.restricted, context={"request": req}).data
        self.assertIsNone(data["body"])

    def test_restricted_body_visible_to_staff(self):
        from evennia_lore.api.serializers import LoreEntrySerializer

        req = self._make_request(is_staff_val=True)
        data = LoreEntrySerializer(self.restricted, context={"request": req}).data
        self.assertEqual(data["body"], "classified")

    def test_restricted_body_visible_after_acquisition(self):
        from evennia_lore.api.serializers import LoreEntrySerializer

        LoreAcquisition.objects.create(
            entry=self.restricted, character=self.char2, character_name=self.char2.key
        )
        req = self._make_request(is_staff_val=False)
        req.user.get_all_puppets.return_value = [self.char2]
        req.user.account = req.user
        data = LoreEntrySerializer(self.restricted, context={"request": req}).data
        self.assertEqual(data["body"], "classified")


# ---------------------------------------------------------------------------
# Web pages: render for real
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF=__name__)
class LoreWebRenderTestCase(EvenniaTest):
    """
    Shared machinery for rendering lore pages for real.

    A CBV returns a lazy TemplateResponse, so a test that only inspects
    context_data never compiles the template — which is how a lore list that
    raised TemplateSyntaxError on every empty result shipped under a green
    suite. Every case below calls response.render().

    RequestFactory + direct view invocation rather than Django's TestClient,
    because the TestClient triggers an Evennia template-context RecursionError
    on authenticated HTML pages.

    EvenniaTest defaults: account/char1 = Developer (staff); account2/char2 =
    non-staff. Bare test accounts have no sessions, so get_all_puppets()
    returns [] — every case that needs a character patches it.
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _request(self, path_="/lore/", user=None):
        request = self.factory.get(path_)
        request.user = AnonymousUser() if user is None else user
        # Evennia's general_context processor reads request.session["puppet"]
        # for any authenticated user, and RequestFactory attaches no session.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def _render(self, view, *, path_="/lore/", user=None, puppet=None, **kwargs):
        request = self._request(path_, user)
        if puppet is None:
            response = view.as_view()(request, **kwargs)
        else:
            with patch.object(user, "get_all_puppets", return_value=[puppet]):
                response = view.as_view()(request, **kwargs)
        response.render()
        html = response.content.decode()
        self.assertIn("evennia_lore/css/evennia_lore.css", html)
        return html


class TestLoreListRenders(LoreWebRenderTestCase):
    def setUp(self):
        super().setUp()
        self.tag = _make_tag("Ruins", is_major=True)
        self.entry = _make_entry(title="The Sunken Road", author=self.char1, summary="A road.")
        self.entry.tags.add(self.tag)

    def test_list_renders_entries_and_theme_badges(self):
        html = self._render(LoreListView)
        self.assertIn("The Sunken Road", html)
        self.assertIn("Ruins", html)
        self.assertIn(f'href="/lore/{self.entry.pk}/"', html)

    def test_empty_list_renders_its_empty_state(self):
        LoreEntry.objects.all().delete()
        self.assertIn("No lore entries found.", self._render(LoreListView))

    def test_empty_filtered_list_says_so(self):
        # The message used to be built as message="...{% if %}...{% endif %}",
        # which does not parse — a tag inside a quoted argument ends the outer
        # tag at the first %}. Both branches are now separate includes.
        html = self._render(LoreListView, path_="/lore/?search=nothing")
        self.assertIn("No lore entries found matching your filters.", html)
        self.assertIn("Clear", html)

    def test_pagination_links_carry_the_active_filter(self):
        # The template used to try to accumulate the query string with nested
        # {% with %} blocks, which cannot work — a {% with %} assignment dies
        # at its own {% endwith %} — so page 2 dropped the filter and showed
        # page 2 of the unfiltered list.
        for i in range(3):
            _make_entry(title=f"Sunken Chapter {i}", author=self.char1)
        request = self._request("/lore/?search=Sunken")
        response = LoreListView.as_view(paginate_by=2)(request)
        response.render()
        html = response.content.decode()
        self.assertIn('href="?search=Sunken&page=2"', html)

    def test_second_page_keeps_every_filter(self):
        tag = _make_tag("Deep & Dark")
        for number in range(21):
            entry = _make_entry(title=f"Chapter {number}", author=self.char1)
            entry.tags.add(tag)
            LoreEntry.objects.filter(pk=entry.pk).update(kind="rumor")
        # Same tag, another kind: on the page only if the filter is lost.
        _make_entry(title="Outsider", author=self.char1).tags.add(tag)
        filters = "tag=Deep+%26+Dark&kind=rumor"
        if apps.is_installed("evennia_regions"):
            region = apps.get_model("evennia_regions", "Region").create_region(
                name="North Vale", creator=None
            )
            for entry in LoreEntry.objects.filter(tags=tag):
                LoreRegionLink.objects.create(entry=entry, region_id=region.pk)
            filters += "&region=North+Vale"
        html = self._render(LoreListView, path_=f"/lore/?{filters}")
        link = filters.replace("&", "&amp;")
        self.assertIn(f'href="?{link}&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 entries", html)
        self.assertNotIn("Outsider", html)
        for page in ("2", "99"):
            with self.subTest(page=page):
                html = self._render(LoreListView, path_=f"/lore/?{filters}&page={page}")
                self.assertIn("Page 2 of 2 · 21 entries", html)
                self.assertEqual(html.count("Chapter "), 1)
                self.assertNotIn("Outsider", html)
                self.assertIn(f'href="?{link}&page=1"', html)

    def test_staff_see_the_approval_queue_link(self):
        html = self._render(LoreListView, user=self.account, puppet=self.char1)
        self.assertIn('href="/lore/queue/"', html)

    def test_anonymous_visitors_are_offered_no_authoring_links(self):
        html = self._render(LoreListView)
        self.assertNotIn('href="/lore/new/"', html)


class TestWholeTagNameFilters(LoreWebRenderTestCase):
    """Tag and theme filters match a whole name in any case and list an entry once."""

    def setUp(self):
        super().setUp()
        ruin = _make_tag("Ruin", is_major=True)
        self.twice = _make_entry("Fallen Arch", author=self.char1)
        self.twice.tags.add(ruin, _make_tag("RUIN"))
        self.longer = _make_entry("Old Keep", author=self.char1)
        self.longer.tags.add(_make_tag("Ruins of Old", is_major=True))
        self.once = _make_entry("Broken Gate", author=self.char1)
        self.once.tags.add(ruin)

    def _titles(self, query):
        response = LoreListView.as_view()(self._request(f"/lore/?{query}"))
        response.render()
        return [entry.title for entry in response.context_data["entries"]]

    def test_web_tag_and_theme_match_the_whole_name(self):
        for query in ("tag=ruin", "theme=RUIN"):
            with self.subTest(query=query):
                self.assertEqual(self._titles(query), ["Broken Gate", "Fallen Arch"])
        html = self._render(LoreListView, path_="/lore/?tag=rui")
        self.assertIn("No lore entries found matching your filters.", html)

    def test_tag_and_theme_together_may_be_different_tags(self):
        harbor = _make_tag("Harbor")
        self.once.tags.add(harbor)
        _make_entry("Low Dock", author=self.char1).tags.add(harbor)
        self.assertEqual(self._titles("tag=harbor&theme=ruin"), ["Broken Gate"])

    def test_api_tag_pages_list_each_entry_once(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from evennia_lore.api.views import LoreEntryViewSet, LoreTagViewSet

        def get(viewset, url):
            request = APIRequestFactory().get(url)
            force_authenticate(request, user=self.account2)
            return viewset.as_view({"get": "list"})(request).data

        ids, url = [], "/api/lore/entries/?tag=ruin&page_size=1"
        while url and len(ids) < 10:
            data = get(LoreEntryViewSet, url)
            ids += [row["id"] for row in data["results"]]
            url = data["next"]
        self.assertEqual(ids, [self.once.pk, self.twice.pk])
        # Searching the tags themselves still takes part of a name.
        tags = get(LoreTagViewSet, "/api/lore/tags/?name=rui")["results"]
        self.assertCountEqual([tag["name"] for tag in tags], ["Ruin", "RUIN", "Ruins of Old"])


class TestLoreDetailRenders(LoreWebRenderTestCase):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(
            title="The Sunken Road",
            author=self.char1,
            body="It runs beneath the harbour.",
            summary="A road.",
        )

    def test_detail_renders_the_body_of_a_public_entry(self):
        html = self._render(LoreDetailView, pk=self.entry.pk)
        self.assertIn("The Sunken Road", html)
        self.assertIn("It runs beneath the harbour.", html)
        self.assertIn("Not recorded", html)

    def test_player_detail_hides_staff_metadata(self):
        html = self._render(LoreDetailView, pk=self.entry.pk)
        self.assertNotIn("Published", html)
        self.assertNotIn("Privacy", html)

    def test_missing_author_uses_the_web_attribution_placeholder(self):
        self.entry.author = None
        self.entry.author_name = "Unknown"
        self.entry.save(update_fields=["author", "author_name"])
        html = self._render(LoreDetailView, pk=self.entry.pk)
        self.assertIn("Unattributed", html)
        self.assertNotIn(">Unknown<", html)

    def test_staff_detail_shows_status_and_privacy_metadata(self):
        html = self._render(LoreDetailView, user=self.account, puppet=self.char1, pk=self.entry.pk)
        self.assertIn("Published", html)
        self.assertIn("Public", html)

    def test_restricted_entry_renders_a_stub_instead_of_the_body(self):
        restricted = _make_entry(
            title="The Ninth Seal",
            author=self.char1,
            body="Secret text.",
            summary="Something is sealed.",
            privacy=LoreEntry.Privacy.RESTRICTED,
        )
        html = self._render(LoreDetailView, pk=restricted.pk)
        self.assertIn("Restricted Content", html)
        self.assertIn("Something is sealed.", html)
        self.assertNotIn("Secret text.", html)

    def test_author_is_offered_edit_and_history(self):
        html = self._render(LoreDetailView, user=self.account, puppet=self.char1, pk=self.entry.pk)
        self.assertIn(f'href="/lore/{self.entry.pk}/edit/"', html)
        self.assertIn(f'href="/lore/{self.entry.pk}/history/"', html)

    @override_settings(LORE_REQUIRE_APPROVAL=True)
    def test_staff_are_offered_approve_and_reject_on_a_submitted_entry(self):
        submitted = _make_entry(title="Draft Lore", author=self.char2)
        self.assertEqual(submitted.status, LoreEntry.Status.SUBMITTED)
        html = self._render(LoreDetailView, user=self.account, puppet=self.char1, pk=submitted.pk)
        self.assertIn(f'action="/lore/{submitted.pk}/approve/"', html)
        self.assertIn(f'action="/lore/{submitted.pk}/reject/"', html)
        self.assertIn('aria-label="Staff actions"', html)

    @unittest.skipUnless(apps.is_installed("evennia_plots"), "requires evennia_plots")
    def test_private_plots_show_only_to_owners_and_staff(self):
        PlotThread = apps.get_model("evennia_plots", "PlotThread")
        for name, owner, privacy in (
            ("Open Tide", self.char1, "public"),
            ("The Veiled Lamp", self.char1, "private"),
            ("The Hidden Bell", self.char2, "private"),
        ):
            plot = PlotThread.create_thread(name, owner, privacy=privacy)
            PlotLoreLink.objects.create(thread_id=plot.pk, entry=self.entry)
        self.account.characters.add(self.char1)
        self.account2.characters.add(self.char2)
        for viewer, user, shown in (
            ("anonymous", None, {"Open Tide"}),
            ("owner", self.account2, {"Open Tide", "The Hidden Bell"}),
            ("staff", self.account, {"Open Tide", "The Hidden Bell", "The Veiled Lamp"}),
        ):
            with self.subTest(viewer=viewer):
                html = self._render(LoreDetailView, user=user, pk=self.entry.pk)
                names = PlotThread.objects.values_list("name", flat=True)
                self.assertEqual({name for name in names if name in html}, shown)

    # -- partner links ------------------------------------------------------
    #
    # region_list / linked_scenes / linked_plots are populated by resolving
    # evennia_regions, evennia_scenes and evennia_plots models at request time.
    # None of the three is installed during a contrib-only run, so the lists
    # are always empty here and the view can never reach those branches. The
    # two cases below render the template directly against the real view
    # context with stub partner objects spliced in — the one thing this
    # environment cannot produce for itself.

    def _detail_html(self, **extra):
        request = self._request(f"/lore/{self.entry.pk}/")
        view = LoreDetailView()
        view.request = request
        view.kwargs = {"pk": self.entry.pk}
        view.object = self.entry
        context = view.get_context_data()
        context.update(extra)
        return render_to_string("evennia_lore/lore_detail.html", context, request=request)

    def _partners(self):
        return {
            "region_list": [SimpleNamespace(pk=7, name="The Harbour")],
            "linked_scenes": [SimpleNamespace(pk=8, title="Low Tide")],
            "linked_plots": [SimpleNamespace(pk=9, name="The Drowning")],
        }

    def test_partner_links_render_as_plain_text_when_routes_are_unmounted(self):
        html = self._detail_html(**self._partners())
        for name in ("The Harbour", "Low Tide", "The Drowning"):
            self.assertIn(name, html)
        # A bare {% url %} raised NoReverseMatch here, turning the whole detail
        # page into a 500. {% url ... as %} assigns "" instead, so the partner
        # name renders as plain text.
        self.assertNotIn("/regions/7/", html)
        self.assertNotIn("/scenes/8/", html)
        self.assertNotIn("/plots/9/", html)

    @override_settings(ROOT_URLCONF=PartnerRoutesUrlConf)
    def test_partner_links_become_links_once_the_routes_are_mounted(self):
        html = self._detail_html(**self._partners())
        self.assertIn('href="/regions/7/"', html)
        self.assertIn('href="/scenes/8/"', html)
        self.assertIn('href="/plots/9/"', html)


class TestLoreCompendiumRenders(LoreWebRenderTestCase):
    def test_compendium_lists_acquired_entries(self):
        entry = _make_entry(title="Tidebound", author=self.char1)
        LoreAcquisition.objects.create(
            entry=entry,
            character=self.char2,
            character_name=self.char2.key,
            source=LoreAcquisition.Source.SHARED,
        )
        html = self._render(
            LoreCompendiumView, path_="/lore/mine/", user=self.account2, puppet=self.char2
        )
        self.assertIn("Tidebound", html)
        self.assertIn("Shared", html)

    def test_compendium_works_without_connecting_in_game(self):
        # Regression: a website visitor with no live session resolved to no
        # character, so their compendium rendered empty.
        entry = _make_entry(title="Tidebound", author=self.char1)
        LoreAcquisition.objects.create(
            entry=entry,
            character=self.char2,
            character_name=self.char2.key,
            source=LoreAcquisition.Source.SHARED,
        )
        self.account2.characters.add(self.char2)
        html = self._render(LoreCompendiumView, path_="/lore/mine/", user=self.account2)
        self.assertIn("Tidebound", html)

    def test_empty_compendium_renders_its_empty_state(self):
        html = self._render(
            LoreCompendiumView, path_="/lore/mine/", user=self.account2, puppet=self.char2
        )
        self.assertIn("acquired any lore yet", html)

    def test_compendium_pages(self):
        for number in range(21):
            LoreAcquisition.objects.create(
                entry=_make_entry(title=f"Chapter {number}", author=self.char1),
                character=self.char2,
                character_name=self.char2.key,
                source=LoreAcquisition.Source.SHARED,
            )

        def page(query):
            return self._render(
                LoreCompendiumView,
                path_=f"/lore/mine/{query}",
                user=self.account2,
                puppet=self.char2,
            )

        html = page("?ref=a+%26+b")
        self.assertIn('href="?ref=a+%26+b&page=2"', html)
        self.assertIn("Page 1 of 2 · 21 entries", html)
        for query in ("?page=2", "?page=99"):
            with self.subTest(query=query):
                html = page(query)
                self.assertIn("Page 2 of 2 · 21 entries", html)
                self.assertEqual(html.count("Chapter "), 1)


class TestArchivedAcquisitions(LoreWebRenderTestCase, EvenniaCommandTest):
    """Archived entries leave a character's lists and counts; the acquisition row stays."""

    def _acquire(self, count):
        """Give char2 *count* entries and return them, newest acquisition last."""
        entries = []
        for number in range(count):
            entry = _make_entry(f"Chapter {number}.", author=self.char1)
            LoreAcquisition.objects.create(
                entry=entry, character=self.char2, character_name=self.char2.key
            )
            entries.append(entry)
        return entries

    def _acquired(self):
        return self.call(CmdLore(), "/acquired", caller=self.char2)

    def _mine(self):
        return self._render(
            LoreCompendiumView, path_="/lore/mine/", user=self.account2, puppet=self.char2
        )

    def test_acquired_command_skips_archived_entries_until_unarchived(self):
        newest = self._acquire(31)[-1]
        row = LoreAcquisition.objects.filter(entry=newest).values().get()
        newest.archive()
        output = self._acquired()
        self.assertEqual(output.count("Chapter "), 30)
        self.assertNotIn(newest.title, output)
        self.assertNotIn("... and", output)
        newest.unarchive()
        output = self._acquired()
        self.assertIn(newest.title, output)
        self.assertIn("... and 1 more", output)
        self.assertEqual(LoreAcquisition.objects.filter(entry=newest).values().get(), row)

    def test_compendium_skips_archived_entries_until_unarchived(self):
        newest = self._acquire(21)[-1]
        newest.archive()
        html = self._mine()
        self.assertEqual(html.count("Chapter "), 20)
        self.assertNotIn(newest.title, html)
        self.assertNotIn("page=2", html)
        newest.unarchive()
        html = self._mine()
        self.assertIn(newest.title, html)
        self.assertIn("Page 1 of 2 · 21 entries", html)

    def test_only_archived_entries_reads_as_empty(self):
        self._acquire(1)[0].archive()
        self.assertIn("You have not yet acquired any lore entries.", self._acquired())
        self.assertIn("acquired any lore yet", self._mine())


class TestLoreQueueRenders(LoreWebRenderTestCase):
    @override_settings(LORE_REQUIRE_APPROVAL=True)
    def test_queue_lists_submitted_entries_with_review_actions(self):
        entry = _make_entry(title="Pending Lore", author=self.char2)
        html = self._render(
            LoreApprovalQueueView, path_="/lore/queue/", user=self.account, puppet=self.char1
        )
        self.assertIn("Pending Lore", html)
        self.assertIn(f'action="/lore/{entry.pk}/approve/"', html)

    @override_settings(LORE_REQUIRE_APPROVAL=True)
    def test_empty_queue_renders_its_empty_state(self):
        html = self._render(
            LoreApprovalQueueView, path_="/lore/queue/", user=self.account, puppet=self.char1
        )
        self.assertIn("No entries awaiting approval.", html)

    @override_settings(LORE_REQUIRE_APPROVAL=False)
    def test_approval_disabled_shows_only_affirmation_requests(self):
        with override_settings(LORE_REQUIRE_APPROVAL=True):
            submitted = _make_entry(title="Older submission", author=self.char2)
        entry = _make_entry(title="Please affirm this", author=self.char2)
        entry.request_affirmation(requested_by=self.char2)
        html = self._render(
            LoreApprovalQueueView, path_="/lore/queue/", user=self.account, puppet=self.char1
        )
        self.assertIn("Lore Review", html)
        self.assertIn("Affirmation requests", html)
        self.assertIn(entry.title, html)
        self.assertNotIn(submitted.title, html)
        self.assertNotIn("No entries awaiting approval.", html)
        self.assertNotIn("Publication approval", html)
        self.assertNotIn("LORE_REQUIRE_APPROVAL", html)
        submitted.refresh_from_db()
        self.assertEqual(submitted.status, LoreEntry.Status.SUBMITTED)

    @override_settings(LORE_REQUIRE_APPROVAL=False)
    def test_approval_disabled_has_an_affirmation_empty_state(self):
        html = self._render(
            LoreApprovalQueueView, path_="/lore/queue/", user=self.account, puppet=self.char1
        )
        self.assertIn("No affirmation requests.", html)
        self.assertNotIn("No entries awaiting approval.", html)

    @override_settings(LORE_REQUIRE_APPROVAL=True)
    def test_approval_enabled_shows_both_review_sections(self):
        submitted = _make_entry(title="Pending publication", author=self.char2)
        with override_settings(LORE_REQUIRE_APPROVAL=False):
            entry = _make_entry(title="Pending affirmation", author=self.char2)
        entry.request_affirmation(requested_by=self.char2)
        html = self._render(
            LoreApprovalQueueView, path_="/lore/queue/", user=self.account, puppet=self.char1
        )
        self.assertIn("Publication approval", html)
        self.assertIn("Affirmation requests", html)
        self.assertIn(submitted.title, html)
        self.assertIn(entry.title, html)

    def test_count_matches_the_rows_on_the_page(self):
        with override_settings(LORE_REQUIRE_APPROVAL=True):
            _make_entry(title="Submitted", author=self.char2)
        with override_settings(LORE_REQUIRE_APPROVAL=False):
            _make_entry(title="Published", author=self.char2)
            entry = _make_entry(title="Please affirm", author=self.char2)
        entry.request_affirmation(requested_by=self.char2)
        for approval, expected in ((True, 2), (False, 1)):
            with (
                self.subTest(approval=approval),
                override_settings(LORE_REQUIRE_APPROVAL=approval),
            ):
                view = LoreApprovalQueueView()
                view.setup(self._request("/lore/queue/", self.account))
                view.object_list = view.get_queryset()
                context = view.get_context_data()
                rows = len(context["entries"]) + len(context["affirmation_requests"])
                self.assertEqual(rows, expected)
                self.assertEqual(queues.review_count(), expected)

    def test_review_queue_remains_staff_only(self):
        from django.core.exceptions import PermissionDenied

        for approval in (True, False):
            with override_settings(LORE_REQUIRE_APPROVAL=approval):
                with self.assertRaises(PermissionDenied):
                    LoreApprovalQueueView.as_view()(self._request("/lore/queue/", self.account2))
                response = LoreApprovalQueueView.as_view()(self._request("/lore/queue/"))
                self.assertEqual(response.status_code, 302)


class TestLoreFormsRender(LoreWebRenderTestCase):
    def test_create_form_renders(self):
        html = self._render(
            LoreCreateView, path_="/lore/new/", user=self.account2, puppet=self.char2
        )
        self.assertIn("Submit Lore Entry", html)
        self.assertIn("Entry details", html)
        self.assertIn("id_title", html)
        self.assertIn('name="csrfmiddlewaretoken"', html)

    def test_edit_form_renders_with_the_existing_entry(self):
        entry = _make_entry(title="Tidebound", author=self.char2, body="Old body.")
        html = self._render(
            LoreEditView,
            path_=f"/lore/{entry.pk}/edit/",
            user=self.account2,
            puppet=self.char2,
            pk=entry.pk,
        )
        self.assertIn("Edit: Tidebound", html)
        self.assertIn("Old body.", html)
        self.assertIn("Save Changes", html)

    def test_lean_form_renders(self):
        html = self._render(
            LoreLeanView, path_="/lore/lean/", user=self.account2, puppet=self.char2
        )
        self.assertIn("Set Investigation Lean", html)
        self.assertIn("id_lean_type", html)
        self.assertIn("Save Lean", html)


class TestLoreHistoryRenders(LoreWebRenderTestCase):
    def setUp(self):
        super().setUp()
        self.entry = _make_entry(title="Tidebound", author=self.char1, body="New body.")

    def test_history_lists_versions_with_diff_links(self):
        version = LoreVersion.create_version(
            parent=self.entry, content="Old body.", editor=self.char1
        )
        html = self._render(
            LoreVersionHistoryView,
            user=self.account,
            puppet=self.char1,
            path_=f"/lore/{self.entry.pk}/history/",
            pk=self.entry.pk,
        )
        self.assertIn(f"v{version.version_number}", html)
        self.assertIn(f'href="/lore/{self.entry.pk}/diff/{version.version_number}/"', html)

    def test_empty_history_renders_its_empty_state(self):
        html = self._render(
            LoreVersionHistoryView,
            user=self.account,
            puppet=self.char1,
            path_=f"/lore/{self.entry.pk}/history/",
            pk=self.entry.pk,
        )
        self.assertIn("No version history yet.", html)

    def test_diff_renders_added_and_removed_lines(self):
        version = LoreVersion.create_version(
            parent=self.entry, content="Old body.", editor=self.char1
        )
        html = self._render(
            LoreVersionDiffView,
            user=self.account,
            puppet=self.char1,
            path_=f"/lore/{self.entry.pk}/diff/{version.version_number}/",
            pk=self.entry.pk,
            version_number=version.version_number,
        )
        self.assertIn("Old body.", html)
        self.assertIn("New body.", html)
        self.assertIn("added lines", html)

    def test_identical_version_renders_the_no_differences_notice(self):
        version = LoreVersion.create_version(
            parent=self.entry, content=self.entry.body, editor=self.char1
        )
        html = self._render(
            LoreVersionDiffView,
            user=self.account,
            puppet=self.char1,
            path_=f"/lore/{self.entry.pk}/diff/{version.version_number}/",
            pk=self.entry.pk,
            version_number=version.version_number,
        )
        self.assertIn("no differences", html)


class TestLoreHistoryAccess(LoreWebRenderTestCase, EvenniaCommandTest):
    """Old text can predate an entry being published or public, so only its author and staff read it."""

    def setUp(self):
        super().setUp()
        from evennia.utils.create import create_object

        self.author, self.holder, self.stranger = (
            create_object("evennia.DefaultCharacter", key=key, location=self.room1, home=self.room1)
            for key in ("Author", "Holder", "Stranger")
        )
        for character in (self.author, self.holder, self.stranger):
            self.account2.characters.add(character)

    def _entry(self, **fields):
        entry = _make_entry(title="Tidebound", author=self.author, body="Secret new.")
        LoreVersion.create_version(parent=entry, content="Secret old.", editor=self.author)
        LoreEntry.objects.filter(pk=entry.pk).update(**fields)
        LoreAcquisition.objects.create(
            entry=entry, character=self.holder, character_name=self.holder.key
        )
        entry.refresh_from_db()
        return entry

    def test_web_history_opens_for_the_author_and_staff_only(self):
        for fields in (
            {"privacy": "public"},
            {"privacy": "restricted"},
            {"status": "submitted"},
        ):
            entry = self._entry(**fields)
            pages = (
                (LoreVersionHistoryView, {"pk": entry.pk}),
                (LoreVersionDiffView, {"pk": entry.pk, "version_number": 1}),
            )
            for view, kwargs in pages:
                for user, puppet in (
                    (None, None),
                    (self.account2, self.stranger),
                    (self.account2, self.holder),
                ):
                    with (
                        self.subTest(view=view.__name__, puppet=puppet, **fields),
                        self.assertRaises(Http404),
                    ):
                        self._render(view, user=user, puppet=puppet, **kwargs)
                for user, puppet in (
                    (self.account2, self.author),
                    (self.account, self.char1),
                ):
                    with (
                        self.subTest(view=view.__name__, puppet=puppet, **fields),
                        patch.object(user, "get_all_puppets", return_value=[puppet]),
                    ):
                        response = view.as_view()(self._request(user=user), **kwargs)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response["Cache-Control"], "private, no-store")
            entry.delete()

    def test_an_archived_entry_has_no_web_history(self):
        entry = self._entry(is_archived=True)
        for user, puppet in (
            (None, None),
            (self.account2, self.author),
            (self.account, self.char1),
        ):
            with self.subTest(puppet=puppet), self.assertRaises(Http404):
                self._render(
                    LoreVersionDiffView, user=user, puppet=puppet, pk=entry.pk, version_number=1
                )

    def test_an_entry_without_an_author_has_no_public_history(self):
        entry = self._entry(author=None)
        with self.assertRaises(Http404):
            self._render(LoreVersionHistoryView, pk=entry.pk)
        self.assertNotIn("/history/", self._render(LoreDetailView, pk=entry.pk))

    def test_lore_page_offers_history_to_the_author_and_staff_only(self):
        entry = self._entry()
        for user, puppet, offered in (
            (None, None, False),
            (self.account2, self.stranger, False),
            (self.account2, self.holder, False),
            (self.account2, self.author, True),
            (self.account, self.char1, True),
        ):
            with self.subTest(puppet=puppet):
                html = self._render(LoreDetailView, user=user, puppet=puppet, pk=entry.pk)
                self.assertEqual("1 version snapshot" in html, offered)
                self.assertEqual(f"/lore/{entry.pk}/history/" in html, offered)

    def test_history_and_diff_commands_answer_the_author_and_staff_only(self):
        for privacy in ("public", "restricted"):
            entry = self._entry(privacy=privacy)
            ref = f"#{entry.entry_number}"
            for caller in (self.stranger, self.holder):
                for command in (f"/history {ref}", f"/diff {ref}=1"):
                    with self.subTest(command=command, caller=caller, privacy=privacy):
                        reply = self.call(CmdLore(), command, caller=caller)
                        self.assertEqual(
                            reply, "Only an entry's author and staff can see its edit history."
                        )
            for caller in (self.author, self.char1):
                with self.subTest(caller=caller, privacy=privacy):
                    self.assertIn("v1", self.call(CmdLore(), f"/history {ref}", caller=caller))
                    diff = self.call(CmdLore(), f"/diff {ref}=1", caller=caller)
                    self.assertIn("Secret old.", diff)
                    self.assertIn("Secret new.", diff)
            entry.delete()


# ---------------------------------------------------------------------------
# Maps integration: the has_lore tile overlay
# ---------------------------------------------------------------------------


def _membership_model():
    """RegionMembership, or None when evennia_regions is not installed."""
    try:
        return apps.get_model("evennia_regions", "RegionMembership")
    except LookupError:
        return None


@unittest.skipUnless(apps.is_installed("evennia_regions"), "requires evennia_regions")
class TestMapsOverlayProvider(EvenniaTest):
    """
    The has_lore overlay: lore attaches to regions, the map draws rooms.

    Behaviour is tested by calling provide() directly, so these cases run
    whether or not evennia_maps is installed — the provider module imports
    nothing from it. They do need evennia_regions: with no regions app there
    is nothing for lore to hang off, which is its own case below.
    """

    def setUp(self):
        super().setUp()
        Region = apps.get_model("evennia_regions", "Region")
        self.region = Region.objects.create(name="The Drowned Coast")
        _membership_model().objects.create(region=self.region, room=self.room1)

    def _provide(self, *rooms, staff=False):
        rooms = rooms or (self.room1,)
        return maps_overlays.provide(sender=None, room_ids=[room.id for room in rooms], staff=staff)

    def _link(self, entry, region=None):
        return LoreRegionLink.objects.create(entry=entry, region_id=(region or self.region).pk)

    def test_published_public_entry_lights_the_room(self):
        self._link(_make_entry("Tidal Rites", author=self.char1))
        self.assertTrue(self._provide()["has_lore"][self.room1.id])

    def test_room_without_a_region_is_absent(self):
        self._link(_make_entry("Tidal Rites", author=self.char1))
        self.assertEqual(self._provide(self.room2)["has_lore"], {})

    def test_region_without_lore_is_absent(self):
        self.assertEqual(self._provide()["has_lore"], {})

    def test_restricted_entry_does_not_light_the_room(self):
        self._link(
            _make_entry("Tidal Rites", author=self.char1, privacy=LoreEntry.Privacy.RESTRICTED)
        )
        self.assertEqual(self._provide()["has_lore"], {})

    def test_unpublished_entry_does_not_light_the_room(self):
        entry = _make_entry("Tidal Rites", author=self.char1)
        entry.status = LoreEntry.Status.DRAFT
        entry.save()
        self.assertEqual(self._provide()["has_lore"], {})

    def test_archived_entry_does_not_light_the_room(self):
        entry = _make_entry("Tidal Rites", author=self.char1)
        self._link(entry)
        entry.archive()
        self.assertEqual(self._provide()["has_lore"], {})

    def test_staff_see_exactly_what_visitors_see(self):
        # A pin is not a link to one entry — it says "there is lore here" on
        # a public page. Widening it for staff would only make the map
        # disagree with the compendium.
        self._link(
            _make_entry("Tidal Rites", author=self.char1, privacy=LoreEntry.Privacy.RESTRICTED)
        )
        self.assertEqual(self._provide(staff=True)["has_lore"], {})

    def test_lore_on_an_archived_region_does_not_light_the_room(self):
        # The tile would claim lore the visitor cannot navigate to: an
        # archived region 404s on its own detail page.
        self._link(_make_entry("Tidal Rites", author=self.char1))
        self.region.archive()
        self.assertEqual(self._provide()["has_lore"], {})

    def test_only_the_primary_region_is_consulted(self):
        Region = apps.get_model("evennia_regions", "Region")
        other = Region.objects.create(name="The Salt Flats")
        _membership_model().objects.create(region=other, room=self.room1, is_primary=True)
        self._link(_make_entry("Tidal Rites", author=self.char1))
        self.assertEqual(self._provide()["has_lore"], {})
        self._link(_make_entry("Salt Rites", author=self.char1), region=other)
        self.assertTrue(self._provide()["has_lore"][self.room1.id])

    def test_empty_room_ids_returns_nothing(self):
        self.assertEqual(maps_overlays.provide(sender=None, room_ids=[], staff=False), {})

    def test_query_count_is_flat_in_room_count(self):
        # The whole overlay design rests on this: one map render, a fixed
        # number of queries, no matter how big the plane.
        _membership_model().objects.create(region=self.region, room=self.room2)
        self._link(_make_entry("Tidal Rites", author=self.char1))
        with self.assertNumQueries(2):
            self._provide(self.room1)
        with self.assertNumQueries(2):
            self._provide(self.room1, self.room2)


class TestMapsOverlayWithoutRegions(EvenniaTest):
    """With no regions app there is nothing to attach lore to."""

    @override_settings(LORE_REGIONS_APP_LABEL="no_such_regions")
    def test_provider_returns_an_empty_overlay(self):
        overlays = maps_overlays.provide(sender=None, room_ids=[self.room1.id], staff=False)
        self.assertEqual(overlays, {"has_lore": {}})


@unittest.skipUnless(
    apps.is_installed("evennia_maps") and apps.is_installed("evennia_regions"),
    "requires evennia_maps and evennia_regions",
)
class TestMapsOverlayWiring(EvenniaTest):
    """LoreConfig.ready() connected the provider to the map's collector."""

    def test_map_collects_the_lore_overlay(self):
        from evennia_maps.overlays import collect_overlays

        Region = apps.get_model("evennia_regions", "Region")
        region = Region.objects.create(name="The Drowned Coast")
        apps.get_model("evennia_regions", "RegionMembership").objects.create(
            region=region, room=self.room1
        )
        LoreRegionLink.objects.create(
            entry=_make_entry("Tidal Rites", author=self.char1), region_id=region.pk
        )
        overlays = collect_overlays([self.room1.id], staff=False)
        self.assertTrue(overlays["has_lore"][self.room1.id])


def _fake_entry_url(pk):
    return f"/lore/{pk}/"


@unittest.skipUnless(apps.is_installed("evennia_regions"), "requires evennia_regions")
@patch.object(maps_overlays, "_entry_url", _fake_entry_url)
class TestMapsRoomPanelLore(EvenniaTest):
    """
    The room panel's lore section: N entries tied to the region, K known.

    char1 is staff in EvenniaTest; the viewer here is char2.
    """

    def setUp(self):
        super().setUp()
        Region = apps.get_model("evennia_regions", "Region")
        self.region = Region.objects.create(name="The Drowned Coast")
        _membership_model().objects.create(region=self.region, room=self.room1)
        self.known = self._entry("Bell Tower")
        self.unknown = self._entry("Ash Market")
        self.secret = self._entry("Cistern Pact", privacy=LoreEntry.Privacy.RESTRICTED)
        LoreAcquisition.objects.create(entry=self.known, character=self.char2)

    def _entry(self, title, **kwargs):
        entry = _make_entry(title, author=self.char1, **kwargs)
        LoreRegionLink.objects.create(entry=entry, region_id=self.region.pk)
        return entry

    def _section(self, *, viewer=None, staff=False, room=None):
        room = room or self.room1
        answer = maps_overlays.provide_detail(
            sender=None, room_id=room.id, room=room, staff=staff, viewer=viewer
        )
        return answer.get("lore")

    def test_known_entries_link_and_unknown_public_ones_are_locked(self):
        section = self._section(viewer=self.char2)
        self.assertEqual(
            section["items"],
            [
                {"label": "Bell Tower", "url": f"/lore/{self.known.pk}/"},
                {
                    "label": "Ash Market",
                    "locked": True,
                    "note": maps_overlays.DEFAULT_LOCKED_NOTE,
                },
            ],
        )
        self.assertEqual(
            section["summary"],
            "3 entries are tied to this region. You know 1. 1 other is only shared by a storyteller.",
        )

    def test_an_unknown_restricted_entry_is_counted_never_titled(self):
        labels = [item["label"] for item in self._section(viewer=self.char2)["items"]]
        self.assertNotIn("Cistern Pact", labels)

    def test_a_known_restricted_entry_is_listed(self):
        LoreAcquisition.objects.create(entry=self.secret, character=self.char2)
        section = self._section(viewer=self.char2)
        self.assertIn("Cistern Pact", [item["label"] for item in section["items"]])
        self.assertEqual(section["summary"], "3 entries are tied to this region. You know 2.")

    def test_without_a_character_nothing_is_known(self):
        section = self._section()
        self.assertTrue(all(item.get("locked") for item in section["items"]))
        self.assertNotIn("You know", section["summary"])

    @override_settings(LORE_MAP_LOCKED_NOTE="ask around")
    def test_the_locked_note_is_the_games_to_word(self):
        self.assertEqual(self._section(viewer=self.char2)["items"][1]["note"], "ask around")

    def test_staff_see_every_entry_linked(self):
        section = self._section(staff=True)
        self.assertEqual(
            [(item["label"], item["note"]) for item in section["items"]],
            [("Ash Market", ""), ("Bell Tower", ""), ("Cistern Pact", "restricted")],
        )
        self.assertTrue(all(item["url"] for item in section["items"]))

    def test_unpublished_and_archived_entries_are_left_out(self):
        draft = self._entry("Draft Notes")
        draft.status = LoreEntry.Status.DRAFT
        draft.save()
        self._entry("Old Tale").archive()
        self.assertEqual(len(self._section(staff=True)["items"]), 3)

    def test_a_room_without_a_region_or_lore_has_no_section(self):
        self.assertIsNone(self._section(viewer=self.char2, room=self.room2))
        LoreRegionLink.objects.all().delete()
        self.assertIsNone(self._section(viewer=self.char2))

    def test_three_queries(self):
        with self.assertNumQueries(3):
            self._section(viewer=self.char2)


@unittest.skipUnless(
    apps.is_installed("evennia_maps") and apps.is_installed("evennia_regions"),
    "requires evennia_maps and evennia_regions",
)
class TestMapsRoomPanelWiring(EvenniaTest):
    """LoreConfig.ready() connected provide_detail to the room panel's seam."""

    def test_the_panel_collects_the_lore_section(self):
        from evennia_maps.detail import collect_sections

        Region = apps.get_model("evennia_regions", "Region")
        region = Region.objects.create(name="The Drowned Coast")
        apps.get_model("evennia_regions", "RegionMembership").objects.create(
            region=region, room=self.room1
        )
        LoreRegionLink.objects.create(
            entry=_make_entry("Tidal Rites", author=self.char1), region_id=region.pk
        )
        sections = collect_sections(self.room1, staff=False, viewer=self.char2)
        self.assertIn("lore", [section["key"] for section in sections])


@unittest.skipUnless(apps.is_installed("evennia_regions"), "requires evennia_regions")
class TestRoomRegion(EvenniaCommandTest):
    """Hints, the map and the session context agree on the room's one region."""

    def _region(self, name, **membership):
        """A region holding room1, with one restricted and one public entry."""
        region = apps.get_model("evennia_regions", "Region").objects.create(name=name)
        _membership_model().objects.create(region=region, room=self.room1, **membership)
        for title, privacy in (("Secret", "restricted"), ("Tale", "public")):
            entry = _make_entry(f"{name} {title}", author=self.char1, privacy=privacy)
            LoreRegionLink.objects.create(entry=entry, region_id=region.pk)
        return region

    def _hints(self):
        output = self.call(CmdHint(), "", caller=self.char2)
        titles = LoreEntry.objects.order_by("entry_number").values_list("title", flat=True)
        return [title for title in titles if title in output]

    def _context_region(self):
        from evennia_lore.integrations.session_context import get_session_context

        return get_session_context(SimpleNamespace(pk=None, room_id=self.room1.pk))["region_id"]

    def _panel(self):
        return maps_overlays.provide_detail(
            sender=None, room_id=self.room1.pk, room=self.room1, staff=True
        )

    def _assert_region(self, region):
        self.assertEqual(self._hints(), [f"{region.name} Secret"])
        self.assertEqual(
            [item["label"] for item in self._panel()["lore"]["items"]],
            [f"{region.name} Secret", f"{region.name} Tale"],
        )
        self.assertEqual(self._context_region(), region.pk)

    def test_flagged_primary_beats_an_earlier_membership(self):
        self._region("Fog")
        self._assert_region(self._region("Coast", is_primary=True))

    def test_archived_primary_falls_back_to_the_earliest_live_region(self):
        sunken = self._region("Sunken", is_primary=True)
        coast = self._region("Coast")
        self._region("Fog")
        sunken.archive()
        self._assert_region(coast)

    def test_only_an_archived_region_means_no_region(self):
        sunken = self._region("Sunken", is_primary=True)
        _make_entry("Room Secret", author=self.char1, privacy="restricted").rooms.add(self.room1)
        sunken.archive()
        self.assertEqual(self._hints(), ["Room Secret"])
        self.assertIsNone(self._context_region())
        self.assertEqual(self._panel(), {})
        pins = maps_overlays.provide(sender=None, room_ids=[self.room1.pk], staff=False)
        self.assertEqual(pins, {"has_lore": {}})


@override_settings(LORE_REGIONS_APP_LABEL="no_such_regions")
class TestRoomRegionWithoutRegions(EvenniaCommandTest):
    def test_hints_still_list_room_entries(self):
        _make_entry("Room Secret", author=self.char1, privacy="restricted").rooms.add(self.room1)
        self.assertIn("Room Secret", self.call(CmdHint(), "", caller=self.char2))


# ---------------------------------------------------------------------------
# Shipped LORE_SESSION_CONTEXT_PROVIDER (integrations/session_context.py)
# ---------------------------------------------------------------------------

_SHIPPED_PROVIDER = "evennia_lore.integrations.session_context.get_session_context"
_HAS_REGIONS_AND_PLOTS = apps.is_installed("evennia_regions") and apps.is_installed("evennia_plots")


@unittest.skipUnless(apps.is_installed("evennia_rptracker"), "requires evennia_rptracker")
class TestShippedSessionContextProvider(EvenniaTest):
    """The provider reads real partner rows; absent partners drop their part."""

    def setUp(self):
        super().setUp()
        from evennia_rptracker.models import RPSession, RPSessionSceneLink

        self.rp_session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.COMPLETED,
        )
        RPSessionSceneLink.objects.create(session=self.rp_session, scene_id=41)
        RPSessionSceneLink.objects.create(session=self.rp_session, scene_id=42)

    def _context(self, session=None):
        from evennia_lore.integrations.session_context import get_session_context

        return get_session_context(session or self.rp_session)

    @unittest.skipUnless(_HAS_REGIONS_AND_PLOTS, "requires evennia_regions and evennia_plots")
    def test_room_primary_region_and_threads_of_overlapping_scenes(self):
        Region = apps.get_model("evennia_regions", "Region")
        coast = Region.objects.create(name="The Drowned Coast")
        overlay = Region.objects.create(name="The Fog Overlay")
        _membership_model().objects.create(region=overlay, room=self.room1)
        _membership_model().objects.create(region=coast, room=self.room1, is_primary=True)

        PlotThread = apps.get_model("evennia_plots", "PlotThread")
        ScenePlotLink = apps.get_model("evennia_plots", "ScenePlotLink")
        threads = [
            PlotThread.create_thread(name=name, creator=None, description="", privacy="public")
            for name in ("Tide", "Lantern", "Elsewhere")
        ]
        ScenePlotLink.objects.create(thread=threads[0], scene_id=41)
        ScenePlotLink.objects.create(thread=threads[1], scene_id=42)
        ScenePlotLink.objects.create(thread=threads[2], scene_id=99)

        self.assertEqual(
            self._context(),
            {
                "room_id": self.room1.pk,
                "region_id": coast.pk,
                "thread_ids": {threads[0].pk, threads[1].pk},
            },
        )

    @override_settings(LORE_REGIONS_APP_LABEL="no_such_regions", LORE_PLOTS_APP_LABEL="no_plots")
    def test_absent_partners_leave_only_the_room(self):
        self.assertEqual(
            self._context(), {"room_id": self.room1.pk, "region_id": None, "thread_ids": set()}
        )

    def test_session_with_no_room_or_scenes(self):
        from evennia_rptracker.models import RPSession

        bare = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            status=RPSession.Status.COMPLETED,
        )
        self.assertEqual(
            self._context(bare), {"room_id": None, "region_id": None, "thread_ids": set()}
        )

    def test_a_failing_part_is_logged_and_the_rest_survive(self):
        with (
            patch(
                "evennia_lore.integrations.session_context.region_id_for_room",
                side_effect=RuntimeError("regions broke"),
            ),
            self.assertLogs("evennia", level="ERROR") as logs,
        ):
            context = self._context()
        self.assertEqual(context["room_id"], self.room1.pk)
        self.assertIsNone(context["region_id"])
        self.assertIsInstance(context["thread_ids"], set)
        self.assertIn("region lookup failed", logs.output[0])

    @override_settings(LORE_SESSION_CONTEXT_PROVIDER=_SHIPPED_PROVIDER)
    def test_drives_the_trickle_through_the_setting(self):
        entry = _make_entry("Room Lore", author=self.char2)
        entry.rooms.add(self.room1)
        pool = _build_pool(self.char1, self.rp_session)
        self.assertEqual(pool, [(entry, 5)])


class TestWebCharacterWithoutLiveSession(EvenniaTest):
    """Regression: a website visitor need not be connected in-game.

    The resolver returned the first live puppet, so an account browsing the
    site without a game session had no character and every write was denied.
    """

    def test_roster_character_resolves_without_a_live_puppet(self):
        from evennia_lore.permissions import get_character_id, require_character

        self.account2.characters.add(self.char2)
        self.assertEqual(get_character_id(self.account2), self.char2.pk)
        request = SimpleNamespace(user=self.account2)
        self.assertEqual(require_character(request), self.char2.pk)


class TestAuthoringNamesTheActingCharacter(EvenniaTest):
    """Authoring pages get ``acting_character``, which the form names as "Posting as"."""

    def test_context_carries_the_character_the_write_will_use(self):
        from django.test import RequestFactory
        from django.views.generic import TemplateView

        from evennia_lore.authoring import AuthoringMixin

        class Probe(AuthoringMixin, TemplateView):
            template_name = "unused.html"

        self.account2.characters.add(self.char2)
        request = RequestFactory().get("/")
        request.user = self.account2
        view = Probe()
        view.setup(request)
        context = view.get_context_data()
        self.assertEqual(context["acting_character"], self.char2)
        self.assertEqual(context["acting_character"].pk, view.get_character())


@unittest.skipUnless(
    apps.is_installed("evennia_xp") and apps.is_installed("evennia_scenes"),
    "lore inspiration needs evennia_xp and evennia_scenes",
)
class TestLoreInspirationPaysParticipants(EvenniaTest):
    """Inspiration pays a scene's seated participants, never its observers."""

    def test_participant_paid_observer_not(self):
        from django.utils import timezone

        SceneParticipant = apps.get_model("evennia_scenes", "SceneParticipant")
        Scene = apps.get_model("evennia_scenes", "Scene")
        scene = Scene.objects.create(
            title="Inspired", room=self.room1, room_name="Room", creator=self.char1
        )
        seated = self.obj1
        SceneParticipant.objects.create(
            scene=scene, character=seated, character_name="Seated", role="participant"
        )
        SceneParticipant.objects.create(
            scene=scene, character=self.char2, character_name="Walk-in", role="observer"
        )
        SceneParticipant.objects.create(
            scene=scene, character=self.char1, character_name="Author", role="participant"
        )
        entry = _make_entry(title="Inspiring", author=self.char1)
        LoreSceneLink.objects.create(entry=entry, scene_id=scene.pk)

        from evennia_lore.integrations.xp import collect_lore_inspiration

        with patch("evennia_xp.gating.resolve_xp_multiplier", return_value=Decimal("1")):
            awards = list(collect_lore_inspiration(timezone.now()))
        self.assertEqual([award.character_id for award in awards], [seated.pk])
