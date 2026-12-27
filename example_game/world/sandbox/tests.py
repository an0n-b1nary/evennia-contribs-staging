"""Sandbox integration tests for the world.sandbox glue and the settings
contract the contribs expect from the game.

The glue listener (world/sandbox/glue.py:on_pose_recorded, connected once in
world/sandbox/apps.py:SandboxConfig.ready) is tested end-to-end through
PosingCharacterMixin.record_pose(), with the downstream consumers mocked at
the contrib boundary - their behavior is covered by the contribs' own
suites. Glue imports both consumers lazily inside the function, so patching
the source modules is sufficient.

The map-overlay cases at the bottom are the opposite kind of test: nothing is
mocked, and the point is precisely what only this game can prove. Each of the
six overlay layers lives in a different contrib and connects itself from that
contrib's own AppConfig.ready(), gated on evennia_maps being installed. No
contrib's own suite can show that all four providers answer the same collect,
because no contrib's test game installs the other three.
"""

import json
from importlib import import_module
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.test import RequestFactory, override_settings
from django.urls import include, path
from evennia.utils.test_resources import EvenniaCommandTest, EvenniaTest, EvenniaTestCase
from typeclasses.characters import Character
from typeclasses.rooms import Room

from world.sandbox.seeding import SeededSandboxMixin
from world.sandbox.test_apartments import ApartmentSeams
from world.sandbox.test_building import (
    BuildingFoundationCommandSeams,
    BuildingFoundationSeams,
    BuildingProposalCategorySeams,
)
from world.sandbox.test_channels import ChannelSeams
from world.sandbox.test_command_syntax import CommandSyntaxSeams
from world.sandbox.test_economy import EconomySeams
from world.sandbox.test_frontier import FrontierSeams
from world.sandbox.test_interiors import BuildingInteriorSeams
from world.sandbox.test_jobs import JobsSeams
from world.sandbox.test_moderation import TestModerationSeams
from world.sandbox.test_moderation_notices import ModerationNoticeSeams
from world.sandbox.test_notices import NoticeSeams
from world.sandbox.test_npcs import NPCCommandSeams, NPCSeams

# Keep the resources seam in the standard sandbox gate as well as the
# explicitly targeted fresh-environment partner profile.
from world.sandbox.test_resources import ResourceSeams
from world.sandbox.test_scene_participation import TestSceneParticipationSeams

urlpatterns = [path("", include("web.urls"))]


class TestPoseRecordedGlue(EvenniaTest):
    """Contract (c): on_pose_recorded fans out to scenes then rptracker."""

    character_typeclass = Character
    room_typeclass = Room

    def test_capture_then_record_in_order(self):
        order = []
        with (
            mock.patch("evennia_scenes.capture.capture_to_scene") as mock_capture,
            mock.patch("evennia_rptracker.record_rp_activity") as mock_record,
        ):
            mock_capture.side_effect = lambda *a, **k: order.append("capture")
            mock_record.side_effect = lambda *a, **k: order.append("record")

            self.char1.record_pose("waves.", pose_type="pose")

            mock_capture.assert_called_once_with(self.char1, "waves.", log_type="pose")
            mock_record.assert_called_once_with(self.char1, self.room1)
            self.assertEqual(order, ["capture", "record"])

    def test_capture_failure_does_not_block_record(self):
        order = []

        def capture_boom(*args, **kwargs):
            order.append("capture")
            raise RuntimeError("boom")

        with (
            mock.patch("evennia_scenes.capture.capture_to_scene") as mock_capture,
            mock.patch("evennia_rptracker.record_rp_activity") as mock_record,
        ):
            mock_capture.side_effect = capture_boom
            mock_record.side_effect = lambda *a, **k: order.append("record")

            # Must not raise despite capture_to_scene blowing up.
            self.char1.record_pose("waves.", pose_type="pose")

            mock_record.assert_called_once_with(self.char1, self.room1)
            self.assertEqual(order, ["capture", "record"])

    def test_no_location_skips_record(self):
        self.char1.location = None
        with (
            mock.patch("evennia_scenes.capture.capture_to_scene") as mock_capture,
            mock.patch("evennia_rptracker.record_rp_activity") as mock_record,
        ):
            self.char1.record_pose("waves.", pose_type="pose")

            mock_capture.assert_called_once_with(self.char1, "waves.", log_type="pose")
            mock_record.assert_not_called()

    def test_ooc_is_captured_but_not_tracked(self):
        # The real +ooc producer fires pose_recorded with pose_type "ooc"; it
        # never calls record_pose. Scenes logs it, rptracker records nothing.
        from evennia_social.commands.ooc import CmdOoc

        with (
            mock.patch("evennia_scenes.capture.capture_to_scene") as mock_capture,
            mock.patch("evennia_rptracker.record_rp_activity") as mock_record,
        ):
            cmd = CmdOoc()
            cmd.caller = self.char1
            cmd.args = "brb"
            cmd.func()

            mock_capture.assert_called_once_with(self.char1, "brb", log_type="ooc")
            mock_record.assert_not_called()


class TestContribSettings(EvenniaTestCase):
    """Contract (d): settings the posing/social contribs expect the game to
    register (see server/conf/settings.py and both contribs' READMEs)."""

    def test_contrib_apps_installed(self):
        self.assertIn("evennia_posing", settings.INSTALLED_APPS)
        self.assertIn("evennia_social", settings.INSTALLED_APPS)
        self.assertIn("evennia_rp_crafting", settings.INSTALLED_APPS)

    def test_social_settings_exist(self):
        self.assertTrue(hasattr(settings, "OOC_ROOM_DBREF"))
        self.assertTrue(hasattr(settings, "TELEPORT_MODE"))

    def test_posing_account_options_registered(self):
        for key in (
            "show_pose_headers",
            "pose_header_format",
            "pose_separator",
            "highlight_enabled",
            "highlight_self_color",
            "highlight_others_color",
        ):
            self.assertIn(key, settings.OPTIONS_ACCOUNT_DEFAULT)

    def test_empty_pose_separator_loads_and_round_trips_without_traceback(self):
        from evennia.utils.optionhandler import InMemorySaveHandler, OptionHandler

        storage = InMemorySaveHandler()
        for value in (None, "---", ""):
            if value is not None:
                storage.add("pose_separator", value)
            handler = OptionHandler(
                None,
                options_dict=settings.OPTIONS_ACCOUNT_DEFAULT,
                savefunc=storage.add,
                loadfunc=storage.get,
            )
            with mock.patch("evennia.utils.optionclasses.logger.log_trace") as trace:
                self.assertEqual(handler.get("pose_separator"), value or "")
                self.assertTrue(handler.get("pose_separator", return_obj=True).loaded)
                trace.assert_not_called()


class TestShippedIntegrationHooks(EvenniaTest):
    """The staff-ticket and lore-context hooks, through this game's settings.

    Each setting now names a function a contrib ships (no world.sandbox glue).
    Driving the real caller proves the dotted path, the partner and the
    callee agree.
    """

    def test_rptracker_pose_spam_sweep_files_a_staff_ticket(self):
        from datetime import timedelta

        from django.utils import timezone

        from evennia_jobs.models import Job, JobType
        from evennia_rptracker.antigaming import sweep_rp_sessions
        from evennia_rptracker.models import RPSession

        now = timezone.now()
        session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.COMPLETED,
            pose_count=25,
            activated_at=now - timedelta(minutes=5),
            ended_at=now - timedelta(minutes=1),
        )
        sweep_rp_sessions(now)
        session.refresh_from_db()
        self.assertEqual(session.status, RPSession.Status.FLAGGED)
        job = Job.objects.get()
        self.assertEqual(job.job_type, JobType.DISCUSS)
        self.assertIsNone(job.author)
        self.assertIn(f"RPSession #{session.pk}", job.description)

    def test_boards_reporter_files_a_staff_ticket(self):
        from evennia_boards.integrations.xp import _call_reporter
        from evennia_jobs.models import Job, JobType

        _call_reporter("Auto-flag: cutscene spam", "Three IC posts in an hour.")
        job = Job.objects.get()
        self.assertEqual((job.job_type, job.title), (JobType.DISCUSS, "Auto-flag: cutscene spam"))

    def test_lore_trickle_gets_room_region_and_threads(self):
        from evennia_lore.selection import _resolve_context
        from evennia_plots.models import PlotThread, ScenePlotLink
        from evennia_regions.models import Region, RegionMembership
        from evennia_rptracker.models import RPSession, RPSessionSceneLink

        region = Region.objects.create(name="The Proving Coast")
        RegionMembership.objects.create(region=region, room=self.room1, is_primary=True)
        thread = PlotThread.create_thread(
            name="Tidewatch", creator=None, description="", privacy="public"
        )
        ScenePlotLink.objects.create(thread=thread, scene_id=7)
        rp_session = RPSession.objects.create(
            character=self.char1,
            character_name=self.char1.key,
            room=self.room1,
            room_name=self.room1.key,
            status=RPSession.Status.COMPLETED,
        )
        RPSessionSceneLink.objects.create(session=rp_session, scene_id=7)
        self.assertEqual(
            _resolve_context(rp_session),
            {"room_id": self.room1.pk, "region_id": region.pk, "thread_ids": {thread.pk}},
        )


# ---------------------------------------------------------------------------
# Regions + maps: the tile-overlay seam, end to end
# ---------------------------------------------------------------------------


class TestScreenreaderCommandSeam(EvenniaTest):
    """Optional command consumers honor the installed partner's real option."""

    def test_consumer_helpers_follow_the_account_preference(self):
        from evennia_accessibility import uses_screenreader

        for enabled in (True, False):
            self.account.options.set("screenreader_mode", str(enabled))
            for name in ("boards", "calendar", "plots", "scenes"):
                with self.subTest(contrib=name, enabled=enabled):
                    consumer = import_module(f"evennia_{name}.commands")
                    self.assertIs(consumer.uses_screenreader, uses_screenreader)
                    self.assertEqual(consumer.uses_screenreader(self.char1), enabled)

    def test_account_cmdset_toggle_drives_every_consumer(self):
        """+screenreader, as the game mounts it, writes what the consumers read.

        Runs against the game's own OPTIONS_ACCOUNT_DEFAULT registration - the
        contrib suite has to fake that with override_settings.
        """
        from commands.default_cmdsets import AccountCmdSet

        command = next(c for c in AccountCmdSet().commands if c.key == "+screenreader")
        command.caller = self.char1
        command.args = ""
        for switch, expected in (("on", True), ("off", False)):
            command.switches = [switch]
            with mock.patch.object(self.char1, "msg"):
                command.func()
            for name in ("boards", "calendar", "plots", "scenes"):
                with self.subTest(switch=switch, contrib=name):
                    consumer = import_module(f"evennia_{name}.commands")
                    self.assertEqual(consumer.uses_screenreader(self.char1), expected)

    def test_enabled_preference_selects_plain_command_output(self):
        from evennia_boards.commands import CmdBoard
        from evennia_boards.models import Board
        from evennia_plots.commands import CmdPlot
        from evennia_plots.models import PlotThread

        Board.objects.create(name="Accessible board")
        PlotThread.create_thread(name="Accessible plot", creator=self.char1)
        self.account.options.set("screenreader_mode", "True")
        for command, method, heading in (
            (CmdBoard(), "_list_boards", "Bulletin Boards: 1 board"),
            (CmdPlot(), "_do_list", "Plots: 1 plot"),
        ):
            with self.subTest(command=command.key):
                command.caller = self.char1
                command.args = ""
                with mock.patch.object(self.char1, "msg") as message:
                    getattr(command, method)()
                self.assertTrue(message.call_args.args[0].startswith(heading))

    def test_enabled_preference_selects_plain_calendar_pages(self):
        from datetime import timedelta

        from django.utils import timezone
        from evennia.server.inputfuncs import text as typed_text

        from evennia_calendar.models import CalendarEvent

        CalendarEvent.objects.create(
            title="Accessible event", scheduled_time=timezone.now() + timedelta(days=1)
        )
        # Pages are plain only for someone who is connected.
        if not self.session.puppet:
            self.account.puppet_object(self.session, self.char1)
        self.account.options.set("screenreader_mode", "True")
        with mock.patch.object(self.char1, "msg") as message:
            typed_text(self.session, "+calendar")
        shown = message.call_args.kwargs.get("text") or message.call_args.args[0]
        shown = shown[0] if isinstance(shown, tuple) else shown
        self.assertTrue(shown.startswith("Upcoming Events: 1 event\n"), shown)
        self.assertNotIn("---", shown)

    def test_commands_import_without_the_optional_accessibility_partner(self):
        import builtins
        from runpy import run_path

        real_import = builtins.__import__

        def without_accessibility(name, *args, **kwargs):
            if name == "evennia_accessibility" or name.startswith("evennia_accessibility."):
                raise ModuleNotFoundError(name)
            return real_import(name, *args, **kwargs)

        self.account.options.set("screenreader_mode", "True")
        for name in ("boards", "calendar", "plots", "scenes"):
            with self.subTest(contrib=name):
                consumer = import_module(f"evennia_{name}.commands")
                # Independent module globals keep the installed consumers intact.
                with mock.patch("builtins.__import__", side_effect=without_accessibility):
                    absent = run_path(consumer.__file__)
                self.assertFalse(absent["uses_screenreader"](self.char1))


def _search_room(key):
    from evennia.utils.search import search_object

    matches = search_object(key)
    assert matches, f"no room named {key!r}"
    return matches[0]


class TestSpawnPoints(SeededSandboxMixin, EvenniaTest):
    """A new character lands in the seeded world, not in stock Limbo.

    These pin the arrangement documented in settings.py's "Spawn points" block.
    They fail if someone repoints START_LOCATION at a room the seeder creates
    (whose dbref moves on every rebuild), or renames the OOC hub without
    updating OOC_ROOM_DBREF.
    """

    character_typeclass = Character
    room_typeclass = Room

    def test_spawn_settings_are_dbrefs(self):
        # Not cosmetic: ObjectDB.objects.get_id() accepts a dbref and nothing
        # else, so a room name here resolves to None and strands the character.
        self.assertTrue(settings.DEFAULT_HOME.startswith("#"))
        self.assertTrue(settings.START_LOCATION.startswith("#"))

    def test_start_location_resolves_to_the_arrival_hall(self):
        # The spawn room and the map origin are two different rooms now: a new
        # player lands in the OOC hub, which is deliberately unmapped, while
        # the grid is anchored on the IC entry room.
        from evennia.objects.models import ObjectDB

        from world.sandbox.management.commands.seed_sandbox import (
            OOC_ROOM_NAME,
            ORIGIN_ROOM_NAME,
        )

        room = ObjectDB.objects.get_id(settings.START_LOCATION)
        self.assertIsNotNone(room)
        self.assertEqual(room.key, OOC_ROOM_NAME)
        self.assertNotEqual(OOC_ROOM_NAME, ORIGIN_ROOM_NAME)

    def test_the_spawn_room_survives_a_reseed(self):
        # The point of the whole arrangement: reseeding must not move the room
        # the spawn settings name.
        from evennia.objects.models import ObjectDB

        from world.sandbox.management.commands.seed_sandbox import OOC_ROOM_NAME

        before = ObjectDB.objects.get_id(settings.START_LOCATION).id
        call_command("seed_sandbox", verbosity=0)
        after = ObjectDB.objects.get_id(settings.START_LOCATION)
        self.assertIsNotNone(after)
        self.assertEqual(before, after.id)
        self.assertEqual(after.key, OOC_ROOM_NAME)

    def test_the_drafting_room_survives_a_reseed(self):
        # It is the one other room the purge spares, and for a reason a test
        # should hold onto: rooms a playtester digs hang off it, so deleting it
        # would cascade their exits away and orphan everything they built.
        from evennia_maps.models import RoomTile

        drafting = _search_room("Drafting Room")
        before = drafting.id
        before_tile = RoomTile.objects.get(room_id=before).id

        call_command("seed_sandbox", verbosity=0)

        after = _search_room("Drafting Room")
        self.assertEqual(before, after.id)
        # And its scratch-plane tile with it - the tile is what a dug room is
        # positioned relative to.
        self.assertEqual(RoomTile.objects.get(room_id=after.id).id, before_tile)

    def test_ooc_room_setting_resolves_by_name(self):
        # OOC_ROOM_DBREF holds a *name*; evennia_social resolves it with
        # search_object(), which is what lets the hub be recreated each seed.
        from evennia_social.commands.navigation import _resolve_ooc_room
        from world.sandbox.management.commands.seed_sandbox import OOC_ROOM_NAME

        room = _resolve_ooc_room()
        self.assertIsNotNone(room)
        self.assertEqual(room.key, OOC_ROOM_NAME)

    def test_the_hub_reaches_the_ic_world_but_is_not_on_the_map(self):
        # The single boundary between the two halves, and it carries no
        # direction alias, so layout.plan() never walks from the IC grid back
        # into the wing: reachable on foot, absent from the grid.
        from evennia_maps.models import RoomTile
        from world.sandbox.management.commands.seed_sandbox import (
            OOC_ROOM_NAME,
            ORIGIN_ROOM_NAME,
        )

        hub = _search_room(OOC_ROOM_NAME)
        plaza = _search_room(ORIGIN_ROOM_NAME)
        self.assertIn(plaza, [ex.destination for ex in hub.exits])
        self.assertIn(hub, [ex.destination for ex in plaza.exits])
        self.assertFalse(RoomTile.objects.filter(room=hub).exists())

    def test_every_spoke_hangs_off_the_hub_with_no_direction(self):
        # Hub-and-spoke, so two moves reaches anything - and every one of those
        # exits is direction-less, which is what keeps the whole wing outside
        # the reach of layout.plan() independently of the room-type guard.
        from evennia_maps.direction import resolve as resolve_direction
        from world.sandbox import content
        from world.sandbox.management.commands.seed_sandbox import OOC_ROOM_NAME

        hub = _search_room(OOC_ROOM_NAME)
        destinations = {ex.destination.db.sandbox_slug for ex in hub.exits}
        self.assertTrue(set(content.OOC_SPOKE_SLUGS).issubset(destinations))
        for ex in hub.exits:
            self.assertIsNone(resolve_direction(ex), f"{ex.key} resolves to a direction")

    def test_a_directional_exit_into_an_ooc_room_still_does_not_map_it(self):
        # The flavor-exit trick above is a *convention*: it keeps the hub off
        # the grid only for as long as nobody digs a directional exit to it.
        # MAPS_UNMAPPABLE_ROOM_TYPES is what makes it a rule, and this is the
        # case that tells the two apart - the exit here carries a canonical
        # direction from a mapped room, which is precisely the input the
        # auto-placement listener exists to act on.
        from evennia.utils import create

        from evennia_maps.models import RoomTile
        from world.sandbox.management.commands.seed_sandbox import (
            OOC_ROOM_NAME,
            ORIGIN_ROOM_NAME,
        )

        hub = _search_room(OOC_ROOM_NAME)
        plaza = _search_room(ORIGIN_ROOM_NAME)
        self.assertEqual(hub.room_type, "ooc")
        self.assertTrue(RoomTile.objects.filter(room=plaza).exists())

        create.create_object("typeclasses.exits.Exit", key="north", location=plaza, destination=hub)
        self.assertFalse(RoomTile.objects.filter(room=hub).exists())

    def test_no_ooc_room_reaches_the_ic_grid(self):
        # The invariant the setting buys, asserted across the whole seed rather
        # than on the one room we happen to remember.
        #
        # Scoped to the *overworld* plane, because there is exactly one
        # deliberate exception and it lives on another one: the Drafting Room
        # holds a pinned tile on the scratch plane, since the auto-placement
        # listener only fires when the room being dug *from* is already mapped.
        # An unmapped drafting room would make `@dig north=X` a silent no-op,
        # which is the trap that room exists to teach around. The exception is
        # allowed because MAPS_UNMAPPABLE_ROOM_TYPES guards the listener, not
        # the explicit write path the seeder uses.
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        mapped_ooc = [
            tile.room_name
            for tile in RoomTile.objects.select_related("plane").filter(
                plane__name=content.PLANE_NAME
            )
            if getattr(tile.room, "room_type", None) == "ooc"
        ]
        self.assertEqual(mapped_ooc, [])

    def test_only_scratch_and_private_preview_ooc_rooms_are_mapped(self):
        # Explicit workbench mappings: the public scratch room and the
        # two off-grid private preview rooms. The rest of the OOC wing is unmapped.
        from evennia_maps.models import RoomTile

        mapped_ooc = {
            tile.room_name
            for tile in RoomTile.objects.select_related("plane")
            if getattr(tile.room, "room_type", None) == "ooc"
        }
        from world.sandbox import content

        self.assertEqual(
            mapped_ooc,
            {
                "Drafting Room",
                *content.PRIVATE_PREVIEW_ROOMS,
                "Two-floor Draft",
                "Draft Upper Floor",
                "Revision Requested",
            },
        )


class TestSeededMapWorld(SeededSandboxMixin, EvenniaTest):
    """seed_sandbox builds a real, mapped world.

    Running the management command rather than hand-building rows: the seed is
    the only thing that ever exercises the derive-the-grid-from-exits path
    (place one origin tile, then layout.plan/apply_plan), and a broken
    direction alias in ROOM_LINKS is invisible until something walks it.
    """

    character_typeclass = Character
    room_typeclass = Room

    def test_every_mapped_room_gets_a_tile(self):
        # Across all three IC planes, not one: the surface, the undercroft
        # under it and the standalone interior are placed by three different
        # mechanisms (a derived walk, the vertical step inside that same walk,
        # and a second walk from its own anchor), and counting only the
        # surface would leave two of the three untested.
        from evennia_maps.models import RoomTile
        from world.sandbox.management.commands.seed_sandbox import (
            MAPPED_ROOM_NAMES,
            PLANE_NAMES,
        )

        tiles = RoomTile.objects.filter(plane__name__in=PLANE_NAMES)
        self.assertEqual(tiles.count(), len(MAPPED_ROOM_NAMES))
        self.assertEqual(
            {tile.room_name for tile in tiles},
            set(MAPPED_ROOM_NAMES),
        )

    def test_the_three_ic_planes_have_the_geometry_they_claim(self):
        # zstack and elevation are not decoration. Two planes sharing a
        # non-blank zstack is the entire condition for Leaflet drawing a
        # base-layer control, and a blank zstack is the entire definition of
        # a plane reached by portal rather than by walking.
        from evennia_maps.models import MapPlane
        from world.sandbox import content

        by_name = {p.name: p for p in MapPlane.objects.all()}
        for name, zstack, elevation, _desc in content.IC_PLANES:
            with self.subTest(plane=name):
                self.assertEqual(by_name[name].zstack, zstack)
                self.assertEqual(by_name[name].elevation, elevation)
        # Said as a property rather than left implicit in the table above.
        stacked = [p for p in by_name.values() if p.zstack == content.ZSTACK]
        self.assertEqual(len(stacked), 2)

    def test_the_undercroft_is_derived_by_walking_down(self):
        # No coordinate is written for any undercroft room. A `down` exit is
        # a vertical direction, so the same walk that lays out the surface
        # crosses into the adjacent elevation at the same (x, y) - which is
        # why the Cistern lands under the Plaza and not merely somewhere.
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        cistern = RoomTile.objects.get(room_name="The Cistern")
        plaza = RoomTile.objects.get(room_name="Sandbox Plaza")
        self.assertEqual(cistern.plane.name, content.UNDERCROFT_PLANE_NAME)
        self.assertEqual((cistern.x, cistern.y), (plaza.x, plaza.y))

    def test_the_interior_is_its_own_walk_on_a_standalone_plane(self):
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        lobby = RoomTile.objects.get(room_name="Consulate Lobby")
        gallery = RoomTile.objects.get(room_name="The Gallery")
        self.assertEqual(lobby.plane.name, content.INTERIOR_PLANE_NAME)
        self.assertEqual((lobby.x, lobby.y), (0, 0))
        self.assertTrue(lobby.pinned)
        # Derived from the lobby by the same walk machinery, one plane over.
        self.assertEqual((gallery.x, gallery.y), (0, 1))

    def test_the_grid_matches_the_exits_it_was_derived_from(self):
        # Only two coordinates in the whole IC world are written by hand, and
        # both are origins. Every position below comes from walking canonical
        # direction aliases out from the plaza. Asserting the shape here is
        # what makes an alias typo a failure rather than a missing tile
        # nobody notices.
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        by_name = {
            t.room_name: (t.x, t.y) for t in RoomTile.objects.filter(plane__name=content.PLANE_NAME)
        }
        self.assertEqual(
            by_name,
            {
                "Sandbox Plaza": (0, 0),
                "The Archive": (0, 1),
                "The Overlook": (0, 2),
                "Consulate Hall": (1, 0),
                "Market Row": (1, 1),
                "Garden Walk": (-1, 0),
                "The Warren": (-1, 1),
                "Harbor Steps": (0, -1),
                "The Causeway": (1, -1),
            },
        )

    def test_terrain_snapshot_follows_the_room_mixin(self):
        # MapsRoomMixin.set_terrain() -> terrain_changed -> tile snapshot,
        # resolved through MAPS_TERRAIN_PRECEDENCE. Proves the mixin is
        # actually in typeclasses.rooms.Room's MRO.
        from evennia_maps.models import RoomTile

        self.assertEqual(RoomTile.objects.get(room_name="Garden Walk").terrain, "forest")
        self.assertEqual(RoomTile.objects.get(room_name="The Overlook").terrain, "hills")

    def test_two_terrain_tags_resolve_to_one_by_precedence(self):
        # Harbor Steps carries both "water" and "urban". The precedence list
        # exists to turn a set into one deterministic answer, and this is the
        # only seeded room that makes it do any work.
        from evennia_maps.models import RoomTile

        room = RoomTile.objects.get(room_name="Harbor Steps").room
        self.assertEqual(set(room.terrain_tags), {"water", "urban"})
        self.assertEqual(RoomTile.objects.get(room_name="Harbor Steps").terrain, "water")

    def test_a_valid_terrain_can_still_have_no_sprite(self):
        # Two different absences, asserted apart:
        #
        #   The Causeway has a terrain ("scrub") with no entry in
        #   MAPS_TERRAIN_TILESET, so the tile draws its terrain's colour.
        #   The Warren has no terrain at all, so it draws the plain
        #   default swatch, and +map/check lints it.
        from evennia_maps.models import RoomTile
        from evennia_maps.views import tile_sprite

        causeway = RoomTile.objects.get(room_name="The Causeway")
        self.assertEqual(causeway.terrain, "scrub")
        self.assertEqual(tile_sprite(causeway.terrain), "")

        warren = RoomTile.objects.get(room_name="The Warren")
        self.assertEqual(warren.terrain, "")

    def test_every_sprited_terrain_has_a_file_on_disk(self):
        # The tileset names URLs under /static/, and a typo there is a broken
        # image on the live map that no view test would notice: tile_sprite()
        # happily returns a URL to nothing.
        from pathlib import Path

        from django.conf import settings

        static_dir = Path(settings.STATICFILES_DIRS[0])
        for terrain, url in settings.MAPS_TERRAIN_TILESET.items():
            with self.subTest(terrain=terrain):
                self.assertTrue(url.startswith("/static/"))
                self.assertTrue((static_dir / url[len("/static/") :]).is_file())

    def test_hangout_types_differ_across_rooms(self):
        # The one overlay with no table behind it: evennia_maps reads the bare
        # attribute duck-typed. Three distinct values, because a layer where
        # every marker is the same letter proves only that the layer draws.
        from evennia_maps.models import RoomTile
        from evennia_maps.views import tile_hangout_type
        from world.sandbox import content

        found = {
            tile.room_name: tile_hangout_type(tile.room)
            for tile in RoomTile.objects.filter(plane__name=content.PLANE_NAME)
        }
        named = {name: value for name, value in found.items() if value}
        self.assertEqual(len(named), len(content.HANGOUTS))
        self.assertEqual(len(set(named.values())), len(content.HANGOUTS))

        from evennia_social import HANGOUT_TYPES

        for name, value in named.items():
            with self.subTest(room=name):
                self.assertIn(value, HANGOUT_TYPES)

    def test_the_portal_has_structural_direction_and_actual_exit_names(self):
        # There is no portal flag anywhere. Consulate Hall gets a portal
        # purely because one of its exits lands on another coordinate space -
        # and the plain "doors" exit that does it carries no direction alias,
        # so the walk that laid out the surface never followed it. The Lobby's
        # `out` links back the same way (P5: any other plane except a floor of
        # the same stack).
        from evennia_maps.api.views import portals_by_room
        from evennia_maps.models import MapPlane, RoomTile
        from world.sandbox import content

        interior = MapPlane.objects.get(name=content.INTERIOR_PLANE_NAME)
        surface = MapPlane.objects.get(name=content.PLANE_NAME)
        surface_portals = portals_by_room(
            [tile.room_id for tile in RoomTile.objects.filter(plane=surface)],
            source_plane=surface,
            staff=True,
        )
        hall = RoomTile.objects.get(room_name="Consulate Hall").room_id
        self.assertEqual(
            surface_portals,
            {
                hall: [
                    {
                        "plane_id": interior.pk,
                        "destination_name": "Consulate Lobby",
                        "direction": "in",
                        "exit_names": ["doors"],
                    }
                ]
            },
        )
        interior_portals = portals_by_room(
            [tile.room_id for tile in RoomTile.objects.filter(plane=interior)],
            source_plane=interior,
            staff=True,
        )
        lobby = RoomTile.objects.get(room_name="Consulate Lobby").room_id
        self.assertEqual(
            interior_portals[lobby],
            [
                {
                    "plane_id": surface.pk,
                    "destination_name": "Consulate Hall",
                    "direction": "out",
                    "exit_names": ["out"],
                }
            ],
        )

    def _room_named(self, name):
        from evennia.objects.models import ObjectDB

        return ObjectDB.objects.get(db_key=name, db_location__isnull=True)

    def test_the_lobby_lists_its_exits_with_tags(self):
        # MapsExitMixin on the reference Exit: `gallery;north` and
        # `study;east` are declared, the doors' way back is keyed `out`.
        lobby = self._room_named("Consulate Lobby")
        self.assertEqual(
            lobby.get_display_exits(self.char1),
            "|wExits:|n |y<N>|n gallery, |y<E>|n study, and |y<OUT>|n",
        )

    def test_o_takes_you_out_of_the_lobby(self):
        lobby = self._room_named("Consulate Lobby")
        hall = self._room_named("Consulate Hall")
        self.char1.move_to(lobby, quiet=True, move_hooks=False)
        self.char1.execute_cmd("o")
        self.assertEqual(self.char1.location, hall)

    def test_the_gardens_way_back_takes_east_from_the_map(self):
        # D33: the Garden's `plaza` exit declares no direction; the Plaza is
        # the cell east of it. The seed's other grid map tags are Sample Home's;
        # the structural IN/OUT tags are pinned in the inferred-tags test below.
        garden = self._room_named("Garden Walk")
        plaza = self._room_named("Sandbox Plaza")
        back = next(e for e in garden.exits if e.key == "plaza")
        self.assertEqual(back.aliases.all(), [])
        tag = back.get_exit_tag()
        self.assertEqual((tag.label, tag.source), ("E", "map"))
        self.assertIn("|y<E>|n plaza", garden.get_display_exits(self.char1))
        for command in ("e", "east", "plaza"):
            with self.subTest(command=command):
                self.char1.move_to(garden, quiet=True, move_hooks=False)
                self.char1.execute_cmd(command)
                self.assertEqual(self.char1.location, plaza)

    def test_the_garden_shares_no_trigger_and_disagrees_with_nothing(self):
        # Guards the Garden against a future shared trigger or a declared
        # direction that contradicts its tile; D33's own seam is the test above.
        from evennia_maps.commands import CmdMap

        command = CmdMap()
        command.caller = self.char1
        lines = command._exit_check_sections()
        self.assertFalse([line for line in lines if "Garden Walk" in line], lines)

    def test_the_seed_has_the_expected_inferred_map_tags(self):
        # Cover both the grid geometry and the retained interiors in the seed.
        from evennia.objects.models import ObjectDB

        found = set()
        for exit_obj in ObjectDB.objects.filter(db_destination__isnull=False):
            get_tag = getattr(exit_obj, "get_exit_tag", None)
            tag = get_tag() if get_tag else None
            if tag is not None and tag.source == "map":
                found.add((exit_obj.location.key, exit_obj.key, tag.label))
        self.assertEqual(
            found,
            {
                ("Garden Walk", "plaza", "E"),
                ("Sample Home", "upstairs", "UP"),
                ("Restricted Bedroom", "Sample Home", "DOWN"),
                ("Consulate Hall", "doors", "IN"),
                ("Sample Home", "sample apartment", "IN"),
                ("Sample Apartment", "Sample Home", "OUT"),
                ("Settlement Trail", "settlement home", "IN"),
                ("Settlement Home", "Settlement Trail", "OUT"),
            },
        )

    def test_sample_home_is_the_courts_sole_interior_and_answers_in(self):
        # The court is unmapped, so Maps cannot infer IN: Building keeps its
        # fallback `in` on the court's only interior entrance.
        from evennia_building.map_nesting import GENERATED_DIRECTION_CATEGORY
        from evennia_building.models import Property

        home = Property.objects.get(name="Sample Home")
        court = self._room_named("Residential Court")
        self.assertEqual(home.anchor, court)
        self.assertEqual(
            home.entrance.aliases.all(return_key_and_category=True),
            [("in", GENERATED_DIRECTION_CATEGORY)],
        )
        self.char1.move_to(court, quiet=True, move_hooks=False)
        self.char1.execute_cmd("in")
        self.assertEqual(self.char1.location, home.entrance.destination)

    def test_sample_homes_upstairs_door_takes_up_from_the_map(self):
        # Building places a home's floors on a private stack at the same x/y,
        # so the undeclared `upstairs` door is UP from the map. Its bedroom is
        # private to the owner on the web map (MAPS_ROOM_VISIBILITY), but only
        # staff and secret rooms are kept from map tags (D34).
        from evennia.objects.models import ObjectDB

        from evennia_maps.permissions import is_room_web_visible

        upstairs = ObjectDB.objects.get(db_key="upstairs")
        self.assertFalse(is_room_web_visible(upstairs.destination, None))
        self.assertEqual(upstairs.aliases.all(), [])
        tag = upstairs.get_exit_tag()
        self.assertEqual((tag.label, tag.source), ("UP", "map"))
        line = upstairs.location.get_display_exits(self.char1)
        self.assertIn("<UP>|n upstairs", line)
        upstairs.at_cmdset_get()
        self.assertEqual(upstairs.ndb.maps_exit_triggers, {"upstairs", "u", "up"})

    def test_map_check_reports_the_undercroft_disagreements(self):
        # The undercroft's hand-placed tiles (content.py's deliberate
        # defects) contradict four declared directions. The tunnel <-> vault
        # pair happens to agree, so it must not be reported.
        from evennia_maps.commands import CmdMap

        command = CmdMap()
        command.caller = self.char1
        lines = command._exit_check_sections()
        start = next(
            i
            for i, line in enumerate(lines)
            if line.startswith("Declared directions that disagree")
        )
        rows = []
        for line in lines[start + 1 :]:
            if not line.startswith("  "):
                break
            rows.append(line)
        for row in (
            "  The Cistern: tunnel (E) — expected (1, 0), found (2, 0)",
            "  Service Tunnel: cistern (W) — expected (1, 0), found (0, 0)",
            "  The Vault: sump (E) — expected (4, 0), found (1, 0)",
            "  The Sump: vault (W) — expected (0, 0), found (3, 0)",
        ):
            self.assertIn(row, rows)
        for agreeing in ("Service Tunnel: vault", "The Vault: tunnel"):
            self.assertFalse([row for row in rows if agreeing in row], rows)

    def test_the_origin_tile_is_pinned(self):
        from evennia_maps.models import RoomTile

        self.assertTrue(RoomTile.objects.get(room_name="Sandbox Plaza").pinned)

    def test_a_reachable_room_is_deliberately_left_off_the_map(self):
        # +map/check's unmapped-neighbour lint needs something to lint. The
        # Study is reached from the Lobby by a canonical `east` exit and still
        # has no tile, which is the ordinary state of a room dug before
        # anybody drew a map.
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        for slug in content.UNMAPPED_SLUGS:
            spec = content.IC_ROOMS_BY_SLUG[slug]
            with self.subTest(room=spec.name):
                self.assertFalse(RoomTile.objects.filter(room_name=spec.name).exists())

    def test_the_unmapped_room_is_reachable_by_a_direction_from_a_mapped_one(self):
        # The lint's precondition, which is the half this game owns. Whether
        # +map/check phrases it correctly is evennia_maps' own test; whether
        # the seeded world gives it anything to find is this one. A flavor
        # exit here would leave the lint permanently silent.
        from evennia_maps.direction import resolve
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        for slug in content.UNMAPPED_SLUGS:
            target = content.IC_ROOMS_BY_SLUG[slug].name
            with self.subTest(room=target):
                reached_from_mapped = [
                    exit_obj
                    for tile in RoomTile.objects.all()
                    for exit_obj in tile.room.exits
                    if exit_obj.destination.key == target and resolve(exit_obj) is not None
                ]
                self.assertTrue(reached_from_mapped)

    def test_the_undercroft_reflow_reports_a_two_step_blocked_cascade(self):
        # The whole reason MISPLACED_TILES exists. A reflow of a map that has
        # been hand-edited must report rather than silently rearrange, and the
        # interesting half is the *second* step: the Vault looks safe to move
        # until you know the Tunnel that holds its target cannot vacate.
        from evennia_maps import layout
        from evennia_maps.models import RoomTile

        plan = layout.plan(RoomTile.objects.get(room_name="The Cistern").room)
        blocked = {entry.room.key: entry.reason for entry in plan.blocked}

        self.assertEqual(blocked.get("Service Tunnel"), layout.BLOCKED_BY_PINNED)
        self.assertEqual(blocked.get("The Vault"), layout.BLOCKED_BY_BLOCKED)
        # The pinned squatter is skipped, not blocked - a different outcome
        # with a different list, and conflating them would hide the cascade.
        self.assertIn("The Sump", {room.key for room, _p, _x, _y in plan.pinned_skips})

    def test_the_squatting_tile_is_pinned_so_the_cascade_is_stable(self):
        # If the Sump were not pinned it would simply move and the whole
        # cascade above would evaporate on the first reflow.
        from evennia_maps.models import RoomTile
        from world.sandbox import content

        for slug, x, y, pinned in content.MISPLACED_TILES:
            spec = content.IC_ROOMS_BY_SLUG[slug]
            with self.subTest(room=spec.name):
                tile = RoomTile.objects.get(room_name=spec.name)
                self.assertEqual((tile.x, tile.y), (x, y))
                self.assertEqual(tile.pinned, pinned)

    def test_seeding_twice_is_idempotent(self):
        # The purge half has to know about the plane, region and scenes, and
        # MapPlane.name is unique — a purge that missed one would raise here
        # rather than quietly doubling the world.
        #
        # Four planes: the three IC ones are purged and rebuilt, the scratch
        # plane is get_or_create-d and deliberately survives. That last one is
        # the case a count of three would have caught as a bug and a count of
        # four asserts as the design.
        #
        # Region membership is counted through all_objects because one of the
        # three regions is archived on purpose - the default manager would
        # hide it, and a purge that missed an archived region would collide on
        # the unique name on the very next run rather than here.
        from evennia_maps.models import MapPlane, RoomTile
        from evennia_regions.models import Region, RegionMembership
        from world.sandbox import content
        from world.sandbox.management.commands.seed_sandbox import (
            MAPPED_ROOM_NAMES,
            PLANE_NAMES,
        )

        expected_memberships = sum(
            1 + len(secondary) for _primary, secondary in content.IC_REGION_MEMBERSHIPS.values()
        )

        call_command("seed_sandbox", verbosity=0)

        from evennia_building.models import DraftRoom

        interior_planes = set(
            MapPlane.all_objects.filter(
                visibility_room_id__in=DraftRoom.objects.values_list("object_id", flat=True)
            ).values_list("name", flat=True)
        )
        self.assertEqual(
            set(MapPlane.all_objects.values_list("name", flat=True)),
            {
                *PLANE_NAMES,
                content.DRAFTING_PLANE_NAME,
                "Frontier Demonstration",
                *content.PRIVATE_PREVIEW_PLANES,
                *interior_planes,
            },
        )
        self.assertEqual(
            RoomTile.objects.filter(plane__name__in=PLANE_NAMES).count(),
            len(MAPPED_ROOM_NAMES),
        )
        self.assertEqual(
            RoomTile.objects.filter(plane__name=content.DRAFTING_PLANE_NAME).count(), 1
        )
        self.assertEqual(Region.all_objects.count(), len(content.REGIONS) + 1)
        # Court, home and apartment, plus gate, two public streets and a separate home.
        self.assertEqual(RegionMembership.objects.count(), expected_memberships + 8)


class TestMapOverlaySeam(SeededSandboxMixin, EvenniaTest):
    """Every overlay layer lights up, from five different contribs.

    This is the end-to-end proof the extraction plan asks for: evennia_maps
    sends collect_tile_overlays once, and evennia_regions, evennia_scenes,
    evennia_lore, evennia_calendar and evennia_social each answer with their
    own keys, with no overlay configuration in settings.py at all.
    """

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_maps.models import RoomTile

        # The overworld plane only. The scratch plane the Drafting Room sits
        # on carries no region membership, no lore and no scenes by design, so
        # including it would make every "every tile is answered" assertion
        # below fail for a room that was never meant to be in the IC world.
        from world.sandbox import content

        self.tiles = list(
            RoomTile.objects.select_related("plane").filter(plane__name=content.PLANE_NAME)
        )
        self.plane = self.tiles[0].plane
        self.room_ids = [tile.room_id for tile in self.tiles]
        self.tile_by_name = {tile.room_name: tile for tile in self.tiles}
        from django.apps import apps

        if apps.is_installed("evennia_rptracker"):
            # The tracker's live state is process-global and test transactions
            # reuse primary keys; start every test with none and restore what
            # was there.
            from evennia_rptracker import tracker

            isolated = mock.patch.dict(tracker._active_sessions, {}, clear=True)
            isolated.start()
            self.addCleanup(isolated.stop)

    def _overlays(self, *, staff=False):
        from evennia_maps.overlays import collect_overlays

        return collect_overlays(self.room_ids, staff=staff)

    def _rp_in(self, name):
        """char1 and char2 roleplay in room ``name`` until both sessions activate."""
        room = self._room(name)
        self.char1.location = room
        self.char2.location = room
        for character in (self.char2, self.char1, self.char1, self.char2):
            character.record_pose(f"{character.key} keeps the scene going.")
        return room

    def _connected(self, *characters):
        """Stand in for the live sessions social's who's-here provider reads."""
        return mock.patch(
            "evennia_social.social.get_connected_characters", return_value=list(characters)
        )

    def _room(self, name):
        from evennia.objects.models import ObjectDB

        return ObjectDB.objects.get(pk=self.tile_by_name[name].room_id)

    def _consulate_hall(self, account):
        """Consulate Hall's tile in ``account``'s overworld tile feed."""
        from django.urls import reverse

        self.client.force_login(account)
        response = self.client.get(reverse("api-plane-tiles", args=[self.plane.pk]))
        self.assertEqual(response.status_code, 200)
        return next(
            tile for tile in response.json()["results"] if tile["room_name"] == "Consulate Hall"
        )

    def _interior_room(self, name):
        # tile_by_name covers the overworld only.
        from evennia_maps.models import RoomTile

        return RoomTile.objects.select_related("room").get(room_name=name).room

    @override_settings(ROOT_URLCONF=__name__)
    def test_activity_inside_the_consulate_rolls_up_onto_consulate_hall(self):
        lobby = self._interior_room("Consulate Lobby")
        self.char1.location = lobby
        self.char2.location = lobby
        for character in (self.char2, self.char1, self.char1, self.char2):
            character.record_pose(f"{character.key} keeps the scene going.")
        with self._connected(self.char1, self.char2):
            tile = self._consulate_hall(self.account2)
        inside = tile["inside"]
        self.assertIs(inside["rp_now"], True)
        self.assertEqual(inside["present_count"], 2)
        self.assertEqual(inside["active_present_count"], 2)
        self.assertEqual([i["via"] for i in inside["interiors"]], ["Consulate Lobby"])
        # The hall's own fields stay its own: no RP there, and its border is
        # still the seeded Kickoff Rehearsal's.
        self.assertIs(tile["rp_now"], False)
        self.assertIs(tile["has_active_scene"], True)
        text = json.dumps(inside)
        for name in (self.char1.key, self.char2.key, "Consulate Interior"):
            self.assertNotIn(name, text)

    @override_settings(ROOT_URLCONF=__name__)
    def test_private_scene_unfindable_people_and_hidden_rooms_inside_stay_hidden(self):
        from evennia.utils import create

        from evennia_scenes.models import Scene
        from evennia_social import presence

        gallery = self._interior_room("The Gallery")
        Scene.objects.create(
            title="Closed sitting",
            room=gallery,
            creator=self.char1,
            privacy=Scene.Privacy.VIEW_PRIVATE,
        )
        lobby = self._interior_room("Consulate Lobby")
        hiding = create.create_object(Character, key="Hiding guest", location=lobby, home=lobby)
        presence.set_visibility(hiding, presence.UNFINDABLE)
        stair = self._interior_room("The Back Stair")
        stair.db.allow_teleport = "secret"
        servant = create.create_object(Character, key="Stair servant", location=stair, home=stair)
        with self._connected(hiding, servant):
            player = self._consulate_hall(self.account2)["inside"]
            staff = self._consulate_hall(self.account)["inside"]
        self.assertIs(player["has_active_scene"], False)
        self.assertEqual(player["active_scenes"], [])
        self.assertEqual(player["present_count"], 0)
        self.assertIs(staff["has_active_scene"], True)
        self.assertEqual([scene["title"] for scene in staff["active_scenes"]], ["Closed sitting"])
        self.assertEqual(staff["present_count"], 2)

    def test_all_eleven_overlay_keys_are_answered(self):
        # The standard Maps keys plus Building's public frontier metadata.
        # A provider that failed
        # to connect degrades to an absent key rather than an error, which is
        # exactly why this has to be asserted somewhere.
        self.char2.location = self._room("Market Row")
        with self._connected(self.char2):
            keys = set(self._overlays())
        self.assertEqual(
            keys,
            {
                "primary_region",
                "has_active_scene",
                "active_scenes",
                "recent_scene_count",
                "recent_scenes",
                "has_lore",
                "upcoming_events",
                "present",
                "frontier",
                "rp_now",
                "recent_rp_seconds",
            },
        )
        from evennia_building.models import DraftRoom, FrontierRoom
        from evennia_maps.overlays import collect_overlays

        public_ids = list(
            FrontierRoom.objects.filter(frontier__state="live").values_list("object_id", flat=True)
        )
        private_ids = list(
            DraftRoom.objects.exclude(object_id__in=public_ids).values_list("object_id", flat=True)
        )
        metadata = collect_overlays([*public_ids, *private_ids], staff=False)["frontier"]
        self.assertEqual(set(metadata), set(public_ids))
        self.assertEqual(len(metadata), 2)
        self.assertTrue(
            all(
                row["approved_by"] and row["reclaimed_by"] and row["promoted_at"]
                for row in metadata.values()
            )
        )

    def test_social_names_who_is_here_and_honors_unfindable(self):
        from evennia_social import presence

        market = self._room("Market Row")
        self.char2.location = market
        self.char1.location = market
        presence.set_visibility(self.char1, presence.UNFINDABLE)
        with self._connected(self.char1, self.char2):
            as_player = self._overlays()["present"]
            as_staff = self._overlays(staff=True)["present"]
        self.assertEqual(as_player, {market.pk: [self.char2.key]})
        self.assertEqual(
            as_staff[market.pk], sorted([f"{self.char1.key} (unfindable)", self.char2.key])
        )

    @override_settings(ROOT_URLCONF=__name__)
    def test_the_live_tile_feed_carries_who_is_here(self):
        from django.urls import reverse

        market = self._room("Market Row")
        self.char2.location = market
        self.client.force_login(self.account2)
        with self._connected(self.char2):
            response = self.client.get(reverse("api-plane-tiles", args=[self.plane.pk]))
        self.assertEqual(response.status_code, 200)
        present = {tile["room_id"]: tile["present"] for tile in response.json()["results"]}
        self.assertEqual(present[market.pk], [self.char2.key])
        self.assertEqual(present[self.tile_by_name["The Archive"].room_id], [])

    @override_settings(ROOT_URLCONF=__name__)
    def test_real_session_presence_honors_the_web_viewers_permissions(self):
        from django.urls import reverse

        from evennia_social import presence

        market = self._room("Market Row")
        self.char1.location = market
        self.account.puppet_object(self.session, self.char1)
        self.assertEqual(self.session.get_puppet(), self.char1)
        url = reverse("api-plane-tiles", args=[self.plane.pk])
        for stored, public_names, staff_names in (
            (presence.FINDABLE, [self.char1.key], [self.char1.key]),
            (presence.UNFINDABLE, [], [f"{self.char1.key} (unfindable)"]),
            ("dark", [], [f"{self.char1.key} (unfindable)"]),  # retired level, still stored
        ):
            self.char1.attributes.add(presence.ATTRIBUTE, stored)
            for account, expected in ((self.account2, public_names), (self.account, staff_names)):
                with self.subTest(stored=stored, account=account.key):
                    self.client.force_login(account)
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    present = {
                        tile["room_id"]: tile["present"] for tile in response.json()["results"]
                    }
                    self.assertEqual(present[market.pk], expected)

    def test_tracked_rp_weighs_recent_activity_in_hours(self):
        # The seed's Archive sessions overlap by an hour: 3 hours, not 4.
        # Market Row has 1. The flagged Overlook session is staff-only.
        archive = self.tile_by_name["The Archive"].room_id
        market = self.tile_by_name["Market Row"].room_id
        overlook = self.tile_by_name["The Overlook"].room_id
        self.assertEqual(self._overlays()["recent_rp_seconds"], {archive: 10800, market: 3600})
        self.assertEqual(
            self._overlays(staff=True)["recent_rp_seconds"],
            {archive: 10800, market: 3600, overlook: 3600},
        )

    def test_reseeding_replaces_the_rp_sessions_rather_than_adding_to_them(self):
        from django.apps import apps
        from django.core.management import call_command

        if not apps.is_installed("evennia_rptracker"):
            self.skipTest("the tracker is not installed")
        from evennia_maps.models import RoomTile
        from evennia_rptracker.models import RPSession
        from world.sandbox import content

        call_command("seed_sandbox", verbosity=0)
        sessions = RPSession.objects.filter(character_name__in=content.SCENE_SPEAKERS)
        self.assertEqual(sessions.count(), len(content.RP_SESSIONS))
        self.assertFalse(RPSession.objects.filter(character__isnull=True).exists())
        self.assertEqual(
            set(sessions.values_list("xp_awarded", "xp_week")),
            {(True, content.RP_SESSION_XP_WEEK)},
        )
        # The rooms are recreated, so read their ids again.
        rooms = dict(
            RoomTile.objects.filter(plane__name=content.PLANE_NAME).values_list(
                "room_name", "room_id"
            )
        )
        self.room_ids = list(rooms.values())
        self.assertEqual(
            self._overlays()["recent_rp_seconds"],
            {rooms["The Archive"]: 10800, rooms["Market Row"]: 3600},
        )

    @override_settings(ROOT_URLCONF=__name__)
    def test_real_poses_light_rp_now_on_the_map(self):
        from django.urls import reverse

        from evennia_rptracker.models import RPSession
        from evennia_social import presence

        archive = self._rp_in("The Archive")
        self.assertEqual(
            RPSession.objects.filter(room=archive, status="active").count(),
            2,
        )
        self.assertEqual(self._overlays()["rp_now"], {archive.pk: True})
        self.client.force_login(self.account2)
        response = self.client.get(reverse("api-plane-tiles", args=[self.plane.pk]))
        self.assertEqual(response.status_code, 200)
        lit = {tile["room_name"] for tile in response.json()["results"] if tile["rp_now"]}
        self.assertEqual(lit, {"The Archive"})

        # One of the two turns unfindable: players elsewhere lose the marker,
        # staff keep it.
        presence.set_visibility(self.char1, presence.UNFINDABLE)
        self.assertEqual(self._overlays()["rp_now"], {})
        self.assertEqual(self._overlays(staff=True)["rp_now"], {archive.pk: True})

    def test_every_recent_window_is_ninety_days(self):
        # The legend and tooltips say "in the last 90 days"; both providers
        # must count over the same window.
        from django.contrib.staticfiles import finders

        from evennia_rptracker.integrations import maps as rptracker_maps
        from evennia_scenes.integrations import maps as scenes_maps

        self.assertEqual(scenes_maps._HEATMAP_WINDOW_DAYS, 90)
        self.assertEqual(rptracker_maps.RECENT_ACTIVITY_DAYS, 90)
        with open(finders.find("evennia_maps/js/evennia_maps.js"), encoding="utf-8") as script:
            self.assertIn("var RECENT_DAYS = 90;", script.read())

    def test_regions_names_every_tile(self):
        from world.sandbox import content

        primary = self._overlays()["primary_region"]
        self.assertEqual(set(primary), set(self.room_ids))
        # Two of the three regions on the surface, not one: an overlay whose
        # every value is identical cannot distinguish "resolved correctly"
        # from "hardcoded".
        visible = {
            content.REGIONS_BY_SLUG["commons"]["name"],
            content.REGIONS_BY_SLUG["waterfront"]["name"],
        }
        self.assertEqual({entry["name"] for entry in primary.values()}, visible)

    def test_a_room_can_hold_a_primary_and_a_secondary_membership(self):
        from evennia_regions.models import RegionMembership
        from world.sandbox import content

        room_id = self.tile_by_name["Market Row"].room_id
        memberships = {
            m.region.name: m.is_primary
            for m in RegionMembership.objects.select_related("region").filter(room_id=room_id)
        }
        self.assertEqual(
            memberships,
            {
                content.REGIONS_BY_SLUG["commons"]["name"]: True,
                content.REGIONS_BY_SLUG["waterfront"]["name"]: False,
            },
        )
        # One deterministic answer on the tile despite two memberships.
        self.assertEqual(
            self._overlays()["primary_region"][room_id]["name"],
            content.REGIONS_BY_SLUG["commons"]["name"],
        )

    def test_an_archived_primary_region_falls_through_to_a_visible_one(self):
        # The undercroft rooms' *flagged* primary is the archived Undercity.
        # primary_for() still answers with it; the map's overlay deliberately
        # diverges and skips archived regions, because the tile label is a
        # link and RegionDetailView resolves through Region.objects - so
        # honouring the flag here would render a link straight to a 404.
        from evennia_maps.models import RoomTile
        from evennia_maps.overlays import collect_overlays
        from evennia_regions.models import RegionMembership
        from world.sandbox import content

        cistern = RoomTile.objects.get(room_name="The Cistern")
        flagged = RegionMembership.objects.get(room_id=cistern.room_id, is_primary=True)
        self.assertEqual(flagged.region.name, content.REGIONS_BY_SLUG["undercity"]["name"])
        self.assertTrue(flagged.region.is_archived)

        overlays = collect_overlays([cistern.room_id], staff=False)
        self.assertEqual(
            overlays["primary_region"][cistern.room_id]["name"],
            content.REGIONS_BY_SLUG["waterfront"]["name"],
        )

    def test_scenes_pin_the_live_room_and_heat_the_closed_ones(self):
        # The heatmap radius is min(4 + 2n, 16), so an even distribution shows
        # only that the layer draws. Three against one is what makes the
        # difference visible, and asserting the exact counts is what stops a
        # later edit flattening it back out without anyone noticing.
        overlays = self._overlays()
        hall = self.tile_by_name["Consulate Hall"].room_id
        archive = self.tile_by_name["The Archive"].room_id
        market = self.tile_by_name["Market Row"].room_id

        self.assertEqual(set(overlays["has_active_scene"]), {hall})
        self.assertEqual(overlays["recent_scene_count"], {archive: 3, market: 1})
        self.assertEqual(len(overlays["recent_scenes"][archive]), 3)
        self.assertGreater(
            overlays["recent_scene_count"][archive], overlays["recent_scene_count"][market]
        )

    def test_lore_lights_one_region_and_not_the_others(self):
        # has_lore is answered per room but decided per region. Lore is
        # attached to the Commons alone, so the Waterfront rooms stay dark -
        # an overlay that is true everywhere is indistinguishable from one
        # that is broken.
        from world.sandbox import content

        lit = set(self._overlays()["has_lore"])
        commons = {
            self.tile_by_name[content.IC_ROOMS_BY_SLUG[slug].name].room_id
            for slug, (primary, _secondary) in content.IC_REGION_MEMBERSHIPS.items()
            if primary == content.LORE_REGION_SLUG
            and content.IC_ROOMS_BY_SLUG[slug].name in self.tile_by_name
        }
        self.assertEqual(lit, commons)
        self.assertTrue(set(self.room_ids) - lit)

    def test_calendar_reaches_a_room_through_the_scene(self):
        from world.sandbox import content

        hall = self.tile_by_name["Consulate Hall"].room_id
        market = self.tile_by_name["Market Row"].room_id
        events = self._overlays()["upcoming_events"]
        self.assertEqual(set(events), {hall, market})
        self.assertEqual(
            events[hall][0]["title"], content.CALENDAR_EVENTS_BY_SLUG["kickoff"]["title"]
        )

    def test_a_staff_event_is_public_lottery_mode_for_players_and_staff(self):
        # is_staff_event selects lottery RSVP mode, not map visibility.
        from world.sandbox import content

        market = self.tile_by_name["Market Row"].room_id
        briefing = content.CALENDAR_EVENTS_BY_SLUG["briefing"]["title"]

        as_player = self._overlays(staff=False)["upcoming_events"]
        self.assertEqual([e["title"] for e in as_player[market]], [briefing])

        as_staff = self._overlays(staff=True)["upcoming_events"]
        self.assertEqual([e["title"] for e in as_staff[market]], [briefing])

    def test_the_collect_is_one_signal_not_one_per_tile(self):
        # The invariant the whole design rests on: overlay cost is flat in
        # tile count.
        #
        # The smaller set is the two rooms that carry data, not an arbitrary
        # slice: a couple of providers skip a follow-up query when nothing in
        # the request has anything to look up (scenes' log-label query is the
        # documented case — "three queries when no room in the request has a
        # recent log to label"). Comparing six rooms against a data-less one
        # would measure that, not room count.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from evennia_maps.overlays import collect_overlays

        # The Archive also has roleplay happening now, so the tracker's RP-now
        # queries run in both requests.
        self._rp_in("The Archive")
        with_data = [
            self.tile_by_name["The Archive"].room_id,
            self.tile_by_name["Consulate Hall"].room_id,
        ]
        collect_overlays(self.room_ids, staff=False)  # warm attribute caches
        with CaptureQueriesContext(connection) as ctx:
            collect_overlays(with_data, staff=False)
        few = len(ctx.captured_queries)
        with CaptureQueriesContext(connection) as ctx:
            collect_overlays(self.room_ids, staff=False)
        many = len(ctx.captured_queries)
        self.assertEqual(few, many)


class TestMapWebSurface(SeededSandboxMixin, EvenniaTest):
    """The routes this game mounts, rendered and reversed for real.

    Both halves catch faults no contrib test can see. A contrib's own suite
    mounts a test URLconf containing that contrib alone, so it cannot show
    that *this* game mounted the routes, under the namespaces the templates
    and the overlay link table expect.
    """

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _render(self, view, path_, *, user=None, **kwargs):
        request = self.factory.get(path_)
        request.user = user or AnonymousUser()
        # Evennia's general_context processor reaches into request.session;
        # RequestFactory attaches none.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        response = view(request, **kwargs)
        response.render()
        return response.content.decode()

    def test_consulate_halls_tile_carries_scene_event_and_portal(self):
        # The server half of #225: the one tile carries the live scene, the
        # upcoming event and the portal together, so the live map can show
        # all three in one panel.
        from rest_framework.test import APIClient

        from evennia_maps.models import MapPlane
        from world.sandbox import content

        surface = MapPlane.objects.get(name=content.PLANE_NAME)
        interior = MapPlane.objects.get(name=content.INTERIOR_PLANE_NAME)
        client = APIClient()
        client.force_authenticate(user=self.account2)
        response = client.get(f"/api/v1/planes/{surface.pk}/tiles/", format="json")
        self.assertEqual(response.status_code, 200)
        hall = next(t for t in response.data["results"] if t["room_name"] == "Consulate Hall")
        self.assertTrue(hall["has_active_scene"])
        self.assertEqual([scene["title"] for scene in hall["active_scenes"]], ["Kickoff Rehearsal"])
        self.assertEqual(
            [event["title"] for event in hall["upcoming_events"]],
            [content.CALENDAR_EVENTS_BY_SLUG["kickoff"]["title"]],
        )
        self.assertEqual(
            hall["portals"],
            [
                {
                    "plane_id": interior.pk,
                    "destination_name": "Consulate Lobby",
                    "direction": "in",
                    "exit_names": ["doors"],
                }
            ],
        )

    def test_outbound_link_table_resolves_every_role(self):
        # overlay_url_templates() drops any role whose route is not mounted,
        # so a missing include here shows up as a popup with no link rather
        # than an error. All four outbound destinations are mounted in
        # web/website/urls.py precisely so this is non-empty.
        from evennia_maps.overlays import overlay_url_templates

        self.assertEqual(set(overlay_url_templates()), {"room", "region", "scene", "event"})

    def test_live_map_finds_the_tile_feed(self):
        # Reverses MAPS_TILES_URL_NAME ("api-plane-tiles"); empty when the
        # API router is not mounted, in which case the live map renders an
        # explanatory notice instead of a blank canvas.
        from evennia_maps.views import tiles_url_template

        self.assertTrue(tiles_url_template())

    def test_svg_map_page_renders_with_its_overlays(self):
        from evennia_maps.models import MapPlane
        from evennia_maps.views import PlaneMapView
        from world.sandbox import content

        plane = MapPlane.objects.get(name=content.PLANE_NAME)
        html = self._render(PlaneMapView.as_view(), f"/map/{plane.pk}/", pk=plane.pk)
        self.assertIn("Sandbox Plaza", html)
        self.assertIn("The Overlook", html)
        # The region link is an overlay value turned into a URL - its presence
        # proves the collect ran and evennia_regions' route is mounted.
        self.assertIn(content.REGIONS_BY_SLUG["commons"]["name"], html)
        self.assertIn("/regions/", html)
        # A sprite URL from MAPS_TERRAIN_TILESET, which only reaches the page
        # through tile_sprite() resolving a real terrain snapshot.
        self.assertIn("/static/sandbox/terrain/", html)

    def test_the_staff_room_is_withheld_from_an_anonymous_visitor(self):
        # The most direct demonstration of the fail-closed visibility rule
        # there is, because what changes is whether a room exists at all as
        # far as the page is concerned. Unlike the OOC wing, the Warren *is*
        # placed on the grid - it is the read side that withholds it.
        from evennia_maps.models import MapPlane, RoomTile
        from evennia_maps.views import PlaneMapView
        from world.sandbox import content

        warren = content.IC_ROOMS_BY_SLUG[content.STAFF_ROOM_SLUG]
        self.assertTrue(RoomTile.objects.filter(room_name=warren.name).exists())

        plane = MapPlane.objects.get(name=content.PLANE_NAME)
        html = self._render(PlaneMapView.as_view(), f"/map/{plane.pk}/", pk=plane.pk)
        self.assertNotIn(warren.name, html)

    def test_both_api_routers_are_reachable_under_one_prefix(self):
        # web/urls.py mounts two DRF routers at the same "api/v1/" prefix.
        # Their route names do not collide, so both feeds resolve; only DRF's
        # own "api-root" is shared, and nothing reverses that.
        from django.urls import resolve, reverse

        self.assertEqual(reverse("api-plane-list"), "/api/v1/planes/")
        self.assertEqual(reverse("api-region-list"), "/api/v1/regions/")
        self.assertEqual(resolve("/api/v1/regions/").url_name, "api-region-list")

    def test_plane_list_page_renders(self):
        from evennia_maps.views import PlaneListView
        from world.sandbox.management.commands.seed_sandbox import PLANE_NAME

        html = self._render(PlaneListView.as_view(), "/map/")
        self.assertIn(PLANE_NAME, html)
        # Tile counts are staff-only — an anonymous visitor must not learn how
        # many rooms a plane holds that they are not being shown.
        self.assertNotIn("6 tiles", html)

    def test_live_map_page_carries_its_link_templates(self):
        # The Leaflet page builds popups client-side from these templates, so
        # a route this game failed to mount shows up as a popup entry with no
        # link rather than as an error anywhere.
        from evennia_maps.models import MapPlane
        from evennia_maps.views import PlaneLiveMapView
        from world.sandbox.management.commands.seed_sandbox import PLANE_NAME

        plane = MapPlane.objects.get(name=PLANE_NAME)
        html = self._render(
            PlaneLiveMapView.as_view(),
            f"/map/{plane.pk}/live/",
            user=self.account2,
            pk=plane.pk,
        )
        self.assertIn("/api/v1/planes/", html)
        self.assertIn("/regions/rooms/", html)
        self.assertIn("/regions/", html)
        self.assertIn("/scenes/", html)
        self.assertIn("/calendar/", html)

    def test_anonymous_live_map_link_redirects_to_a_rendered_static_map(self):
        from django.urls import reverse

        from evennia_maps.models import MapPlane
        from world.sandbox.management.commands.seed_sandbox import PLANE_NAME

        plane = MapPlane.objects.get(name=PLANE_NAME)
        response = self.client.get(reverse("evennia_maps:plane-live-map", args=[plane.pk]))
        self.assertRedirects(response, reverse("evennia_maps:plane-detail", args=[plane.pk]))

    def test_region_page_renders_its_member_rooms(self):
        from evennia_regions.models import Region
        from evennia_regions.views import RegionDetailView
        from world.sandbox import content

        name = content.REGIONS_BY_SLUG["commons"]["name"]
        region = Region.objects.get(name=name)
        html = self._render(RegionDetailView.as_view(), f"/regions/{region.pk}/", pk=region.pk)
        self.assertIn(name, html)
        self.assertIn("Sandbox Plaza", html)
        plaza = _search_room("Sandbox Plaza")
        self.assertIn(f"/regions/rooms/{plaza.pk}/", html)
        self.assertIn("Related lore", html)
        # The staff room is a member and is still withheld: the region page
        # applies the same visibility rule the map does, which is the point of
        # having it in one place rather than per-view.
        self.assertNotIn(content.IC_ROOMS_BY_SLUG[content.STAFF_ROOM_SLUG].name, html)

    def test_scene_page_renders_public_number_and_related_content(self):
        from evennia_scenes.models import Scene
        from evennia_scenes.views import SceneDetailView

        scene = Scene.objects.get(title="Market Day")
        html = self._render(SceneDetailView.as_view(), f"/scenes/{scene.pk}/", pk=scene.pk)
        self.assertIn(f"#{scene.scene_number}", html)
        self.assertIn("Market day winds down.", html)
        self.assertIn("Rumors from the Archive", html)
        self.assertIn("The Founding Storm", html)
        self.assertIn("Staff Briefing", html)

    def test_room_page_links_back_to_real_regions_and_maps(self):
        from evennia_regions.views import RoomDetailView

        plaza = _search_room("Sandbox Plaza")
        html = self._render(RoomDetailView.as_view(), "/regions/rooms/", pk=plaza.pk)
        self.assertIn("Sandbox Plaza", html)
        self.assertIn("/map/", html)
        self.assertIn("/regions/", html)
        self.assertNotIn(f"#{plaza.pk}", html)

    def test_scene_links_follow_partner_visibility_and_survive_absent_partners(self):
        from evennia_calendar.models import CalendarEvent
        from evennia_lore.models import LoreEntry
        from evennia_plots.models import PlotThread
        from evennia_scenes.models import Scene
        from evennia_scenes.views import SceneDetailView

        scene = Scene.objects.get(title="Market Day")
        LoreEntry.objects.filter(title="Rumors from the Archive").update(
            status=LoreEntry.Status.SUBMITTED
        )
        PlotThread.objects.filter(name="The Founding Storm").update(
            privacy=PlotThread.Privacy.PRIVATE
        )
        CalendarEvent.objects.filter(title="Staff Briefing").update(is_cancelled=True)
        with override_settings(REGIONS_ROOM_VISIBILITY="evennia_regions.tests._always_hidden"):
            html = self._render(SceneDetailView.as_view(), "/scenes/", pk=scene.pk)
        self.assertNotIn("Rumors from the Archive", html)
        self.assertNotIn("The Founding Storm", html)
        self.assertNotIn("Staff Briefing", html)
        self.assertNotIn("Market Row", html)
        self.assertIn("Location unavailable", html)

        with override_settings(
            SCENES_LORE_APP_LABEL="missing_lore",
            SCENES_PLOTS_APP_LABEL="missing_plots",
            SCENES_CALENDAR_APP_LABEL="missing_calendar",
        ):
            html = self._render(SceneDetailView.as_view(), "/scenes/", pk=scene.pk)
        self.assertIn("Market day winds down.", html)
        self.assertNotIn("Related content", html)


class TestEveryWebSurfaceIsMounted(SeededSandboxMixin, EvenniaTest):
    """All nine contrib web surfaces resolve, and their landing pages render.

    This is the check the wiring rule exists for. Each contrib already renders
    its own pages in its own suite, against a test URLconf that mounts that
    contrib alone. What no contrib suite can show is that *this* game mounted
    the routes, at the right prefix, under the right namespace - and namespace
    is the part that differs per contrib for real reasons (see
    web/website/urls.py). A wrong choice there is a NoReverseMatch on a page
    nobody visits until a playtester does.

    Anonymous, because that is who arrives from a link.
    """

    character_typeclass = Character
    room_typeclass = Room

    # (reverse name, the URL prefix it must land under). Names carry a
    # namespace exactly where web/website/urls.py supplies one; the bare ones
    # are bare on purpose and would break if wrapped.
    LANDING_ROUTES = (
        ("evennia_maps:plane-list", "/map/"),
        ("evennia_regions:region-list", "/regions/"),
        ("evennia_calendar:calendar-list", "/calendar/"),
        ("evennia_plots:plot-list", "/plots/"),
        ("evennia_scenes:scene-list", "/scenes/"),
        ("evennia_boards:board-list", "/boards/"),
        ("lore-list", "/lore/"),
        ("job-list", "/jobs/"),
        ("xp-summary", "/xp/"),
        ("evennia_guides:guide-index", "/guide/"),
    )

    def test_every_landing_route_reverses_under_its_prefix(self):
        from django.urls import reverse

        for name, prefix in self.LANDING_ROUTES:
            with self.subTest(route=name):
                self.assertTrue(reverse(name).startswith(prefix))

    def test_every_landing_page_responds(self):
        # Through the test client rather than a RequestFactory: the client
        # resolves the URL itself, so a route that reverses but is mounted
        # under a URLconf this game does not actually use still fails here.
        #
        # A redirect counts as mounted. Several of these surfaces send an
        # anonymous visitor to the login page, which is the contrib deciding
        # who may read it - not this game failing to wire it up.
        from django.urls import reverse

        for name, _prefix in self.LANDING_ROUTES:
            with self.subTest(route=name):
                response = self.client.get(reverse(name))
                self.assertIn(response.status_code, (200, 302))


class TestBoardsPostPageSeam(EvenniaTest):
    """Boards' post page and Mark board read under this game's real URLconf.

    The test client posts here because a redirect renders no HTML. The client
    enforces CSRF only when asked to, so the first POST asks.
    """

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        from evennia_boards.models import Board, Post

        self.board = Board.objects.create(name="Seam board")
        self.post = Post.create_post(self.board, None, "Seam post title", "Seam post body")

    def test_post_page_and_mark_read_routes_are_mounted(self):
        from django.urls import reverse

        post_url = reverse("evennia_boards:post-detail", args=[self.board.pk, self.post.pk])
        mark_url = reverse("evennia_boards:board-mark-read", args=[self.board.pk])
        self.assertEqual(post_url, f"/boards/{self.board.pk}/posts/{self.post.pk}/")
        self.assertEqual(mark_url, f"/boards/{self.board.pk}/mark-read/")
        response = self.client.get(post_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Seam post body", response.content.decode())
        self.assertEqual(self.client.get(mark_url).status_code, 405)

    def test_mark_read_needs_csrf_then_marks_the_board_with_a_message(self):
        from django.contrib.messages import get_messages
        from django.test import Client
        from django.urls import reverse

        from evennia_boards.models import BoardReadMark

        mark_url = reverse("evennia_boards:board-mark-read", args=[self.board.pk])
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.account)
        self.assertEqual(strict.post(mark_url).status_code, 403)
        self.assertFalse(BoardReadMark.objects.exists())

        self.client.force_login(self.account)
        response = self.client.post(mark_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/boards/{self.board.pk}/")
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            ["Marked Seam board read."],
        )
        self.assertEqual(
            BoardReadMark.objects.get(account=self.account, board=self.board).post_number,
            self.post.post_number,
        )

    def test_new_and_edit_board_routes_are_mounted_and_need_csrf_and_staff(self):
        from django.test import Client
        from django.urls import reverse

        from evennia_boards.models import Board

        new_url = reverse("evennia_boards:board-create")
        edit_url = reverse("evennia_boards:board-edit", args=[self.board.pk])
        self.assertEqual(new_url, "/boards/new/")
        self.assertEqual(edit_url, f"/boards/{self.board.pk}/edit/")
        data = {"name": "Web board", "description": "", "board_type": "ooc", "position": ""}
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.account)
        self.assertEqual(strict.post(new_url, data).status_code, 403)

        self.account2.permissions.clear()
        self.client.force_login(self.account2)
        for url in (new_url, edit_url):
            self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(Board.objects.count(), 1)

        self.client.force_login(self.account)
        response = self.client.post(new_url, data)
        board = Board.objects.get(name="Web board")
        self.assertRedirects(response, f"/boards/{board.pk}/", fetch_redirect_response=False)
        self.assertEqual(board.order, 2)

    def test_archive_routes_are_mounted_and_need_csrf_and_staff(self):
        from django.test import Client
        from django.urls import reverse

        archive_url = reverse("evennia_boards:board-archive", args=[self.board.pk])
        restore_url = reverse("evennia_boards:board-restore", args=[self.board.pk])
        archived_url = reverse("evennia_boards:board-archived")
        self.assertEqual(archive_url, f"/boards/{self.board.pk}/archive/")
        self.assertEqual(restore_url, f"/boards/{self.board.pk}/restore/")
        self.assertEqual(archived_url, "/boards/archived/")

        self.account2.permissions.clear()
        self.client.force_login(self.account2)
        self.assertEqual(self.client.get(archived_url).status_code, 403)
        for url in (archive_url, restore_url):
            self.assertEqual(self.client.post(url).status_code, 403)

        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.account)
        self.client.force_login(self.account)
        for url, archived in ((archive_url, True), (restore_url, False)):
            with self.subTest(url=url):
                self.assertEqual(strict.post(url).status_code, 403)
                self.board.refresh_from_db()
                self.assertEqual(self.board.is_archived, not archived)
                self.assertEqual(self.client.post(url).status_code, 302)
                self.board.refresh_from_db()
                self.assertEqual(self.board.is_archived, archived)
                listed = restore_url in self.client.get(archived_url).content.decode()
                self.assertEqual(listed, archived)

    def test_the_front_page_leaves_out_an_archived_board(self):
        self.assertIn("Seam post title", self.client.get("/").content.decode())
        self.board.archive()
        self.assertNotIn("Seam post title", self.client.get("/").content.decode())


class TestBoardsManageSeam(EvenniaCommandTest):
    """Staff make a board in character and from character select."""

    character_typeclass = Character
    room_typeclass = Room

    def test_both_command_sets_create_a_board(self):
        from commands.default_cmdsets import AccountCmdSet, CharacterCmdSet

        for number, (cmdset, caller) in enumerate(
            ((CharacterCmdSet, self.char1), (AccountCmdSet, self.account)), start=1
        ):
            with self.subTest(cmdset=cmdset.__name__):
                command = next(cmd for cmd in cmdset().commands if cmd.key == "+bb")
                self.call(
                    type(command)(),
                    f"/create Board {number}x=",
                    f"Created Board {number}x as board {number}.",
                    caller=caller,
                )


class TestLoreReviewSurface(EvenniaTest):
    """The shared review page renders under the reference game's real web shell."""

    def test_both_approval_modes_render_with_affirmation_requests(self):
        from evennia_lore.models import LoreEntry
        from evennia_lore.views import LoreApprovalQueueView

        with override_settings(LORE_REQUIRE_APPROVAL=True):
            submitted = LoreEntry.create_entry(title="Awaiting publication", author=self.char2)
        with override_settings(LORE_REQUIRE_APPROVAL=False):
            published = LoreEntry.create_entry(title="Awaiting affirmation", author=self.char2)
        published.request_affirmation(requested_by=self.char2)
        request = RequestFactory().get("/lore/queue/")
        request.user = self.account
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()

        for approval in (True, False):
            with self.subTest(approval=approval):
                with override_settings(LORE_REQUIRE_APPROVAL=approval):
                    response = LoreApprovalQueueView.as_view()(request)
                    response.render()
                html = response.content.decode()
                self.assertIn("Lore Review", html)
                self.assertIn(published.title, html)
                self.assertIn('aria-label="Primary"', html)
                self.assertEqual(submitted.title in html, approval)
                self.assertEqual("Publication approval" in html, approval)


class TestNavCoversEveryWebSurface(EvenniaTest):
    """The navbar reaches every surface this game mounts, and cannot 500 the site.

    TestEveryWebSurfaceIsMounted proves the nine contrib routes are wired. That
    is necessary and not sufficient: for most of this game's life all nine were
    mounted and none appeared in the menu, so a playtester had to type URLs. This
    class is the other half - what is mounted is reachable by clicking.

    The coverage test reads LANDING_ROUTES off that class rather than restating
    the list, so mounting a tenth contrib without adding it to the menu fails
    here instead of shipping an invisible page.
    """

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def _request(self, path="/", user=None):
        request = self.factory.get(path)
        request.user = user if user is not None else AnonymousUser()
        return request

    def test_every_landing_route_is_reachable_from_the_nav(self):
        from web.website.nav import ACCOUNT_LINKS, NAV_GROUPS

        in_menu = {name for _label, table in NAV_GROUPS for _lbl, name, _gate in table}
        in_menu |= {name for _label, name, _gate in ACCOUNT_LINKS}

        for name, _prefix in TestEveryWebSurfaceIsMounted.LANDING_ROUTES:
            with self.subTest(route=name):
                self.assertIn(name, in_menu)

    def test_nav_drops_unresolvable_routes(self):
        """A route that does not reverse costs one entry, not the whole site.

        This is the contract the menu exists for: it is included from base.html,
        so a NoReverseMatch here would be a 500 on every page. Same behaviour as
        evennia_maps.overlays.overlay_url_templates().
        """
        from web.website import nav

        broken = (("Setting", (("Nowhere", "no-such-route-name", nav.PUBLIC),)),)
        with mock.patch.object(nav, "NAV_GROUPS", broken):
            menu = nav.build_menu(self._request())

        self.assertEqual(menu["groups"], [])

    def test_nav_hides_gated_entries_from_anonymous(self):
        from web.website.nav import build_menu

        menu = build_menu(self._request())
        labels = [item["label"] for group in menu["groups"] for item in group["items"]]

        self.assertIn("All Maps", labels)
        self.assertIn("Lore", labels)
        self.assertEqual(menu["account"]["personal"], [])
        self.assertEqual(menu["account"]["staff"], [])

    def test_nav_shows_personal_but_not_staff_entries_to_a_player(self):
        from web.website.nav import build_menu

        for permission in self.account.permissions.all():
            self.account.permissions.remove(permission)
        # Django admin status is not the Evennia Builder permission.
        self.account.is_staff = True
        menu = build_menu(self._request(user=self.account))

        self.assertEqual(
            [item["label"] for item in menu["account"]["personal"]],
            ["My Notices", "My Building", "My XP", "My Tickets", "My Lore"],
        )
        self.assertEqual(menu["account"]["staff"], [])

    def test_nav_shows_staff_entries_to_staff(self):
        from web.website.nav import build_menu

        self.account.permissions.add("Builder")
        self.account.is_staff = False
        menu = build_menu(self._request(user=self.account))

        self.assertEqual(
            [item["label"] for item in menu["account"]["staff"]],
            ["Staff dashboard", "Lore Queue", "All Jobs", "Plot Arcs"],
        )

    def test_nav_marks_the_active_group(self):
        from web.website.nav import build_menu

        menu = build_menu(self._request(path="/scenes/"))
        active = [group["label"] for group in menu["groups"] if group["active"]]

        self.assertEqual(active, ["Events"])

    def test_a_detail_page_activates_its_section(self):
        """Prefix matching, so /scenes/12/ lights up Scenes and not just /scenes/."""
        from web.website.nav import build_menu

        menu = build_menu(self._request(path="/scenes/12/"))
        active = [
            item["label"] for group in menu["groups"] for item in group["items"] if item["active"]
        ]

        self.assertEqual(active, ["All Scenes"])

    def test_events_put_happening_now_before_all_scenes(self):
        from web.website.nav import build_menu

        menu = build_menu(self._request())
        events = next(group for group in menu["groups"] if group["label"] == "Events")
        self.assertEqual(
            [item["label"] for item in events["items"]],
            ["Happening Now", "All Scenes", "Plots", "Calendar"],
        )

    def test_longest_prefix_wins_across_menus(self):
        """/lore/mine/ activates "My Lore" only - not "Lore" as well.

        Both /lore/ and /lore/mine/ prefix-match the path, which is why the
        active entry is chosen across the whole menu at once rather than
        per-list.
        """
        from web.website.nav import build_menu

        for permission in self.account.permissions.all():
            self.account.permissions.remove(permission)
        self.account.is_staff = True
        menu = build_menu(self._request(path="/lore/mine/", user=self.account))

        active = [
            item["label"] for group in menu["groups"] for item in group["items"] if item["active"]
        ]
        active += [item["label"] for item in menu["account"]["personal"] if item["active"]]

        self.assertEqual(active, ["My Lore"])


class TestBaseTemplateOverride(SeededSandboxMixin, EvenniaTest):
    """The two assets this game's base.html override brings back to life.

    Both were shipped-but-inert before it existed, and neither is visible to any
    contrib's own suite: a contrib renders against a test URLconf with stock
    base.html, where its breadcrumb block simply has nowhere to go.
    """

    character_typeclass = Character
    room_typeclass = Room

    def test_breadcrumbs_render_on_a_contrib_page(self):
        """46 contrib templates define {% block breadcrumbs %}; stock base.html has none."""
        from django.urls import reverse

        response = self.client.get(reverse("evennia_scenes:scene-list"))

        self.assertEqual(response.status_code, 200)
        self.assertIn('aria-label="Breadcrumb"', response.content.decode())

    def test_accessibility_stylesheet_is_linked(self):
        """evennia_accessibility ships this CSS; nothing referenced it before."""
        from django.urls import reverse

        response = self.client.get(reverse("evennia_scenes:scene-list"))

        self.assertIn("evennia_accessibility/css/accessibility.css", response.content.decode())

    def test_the_grouped_menu_renders(self):
        from django.urls import reverse

        html = self.client.get(reverse("evennia_scenes:scene-list")).content.decode()

        for label in ("Setting", "Events", "Community"):
            with self.subTest(group=label):
                self.assertIn(f">{label}</a>", html)


class TestSandboxIndex(SeededSandboxMixin, EvenniaTest):
    """The home page: it renders, it stays correct when empty, and it does not leak.

    Anonymous throughout, because that is who arrives from a link - and because
    the leak cases only mean anything for a viewer with no permissions at all.
    """

    character_typeclass = Character
    room_typeclass = Room

    def test_map_widget_chooses_a_working_destination_for_each_viewer(self):
        from django.urls import reverse
        from web.website.views.index import _map_summary

        from evennia_maps.models import MapPlane

        for user, route in (
            (AnonymousUser(), "evennia_maps:plane-detail"),
            (self.account2, "evennia_maps:plane-live-map"),
        ):
            with self.subTest(authenticated=user.is_authenticated):
                request = RequestFactory().get("/")
                request.user = user
                request.session = {}
                summary = _map_summary(request)
                plane = MapPlane.objects.get(name=summary["plane_name"])
                self.assertEqual(summary["url"], reverse(route, args=[plane.pk]))

    def test_map_widget_falls_back_when_the_live_api_is_unmounted(self):
        from django.urls import reverse
        from web.website.views.index import _map_summary

        from evennia_maps.models import MapPlane

        request = RequestFactory().get("/")
        request.user = self.account2
        request.session = {}
        with override_settings(MAPS_TILES_URL_NAME=""):
            summary = _map_summary(request)
        plane = MapPlane.objects.get(name=summary["plane_name"])
        self.assertEqual(summary["url"], reverse("evennia_maps:plane-detail", args=[plane.pk]))

    def _index(self):
        from django.urls import reverse

        response = self.client.get(reverse("index"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_index_renders_every_widget(self):
        html = self._index()

        for heading in (
            "Happening Now",
            "Upcoming Events",
            "The Map",
            "Recent Activity",
            "Systems on this sandbox",
        ):
            with self.subTest(widget=heading):
                self.assertIn(heading, html)

    def test_index_does_not_leak_a_view_private_scene(self):
        """The fail-closed case. VIEW_PRIVATE is outside WEB_READABLE_PRIVACY.

        Both a running scene (Happening Now) and a closed one (Recent Activity)
        are seeded, because the two widgets reach the model by different paths
        and only one of them copies SceneListView.
        """
        from django.utils import timezone

        from evennia_scenes.models import Scene

        Scene.objects.create(
            title="Secret Conclave",
            status=Scene.Status.ACTIVE,
            privacy=Scene.Privacy.VIEW_PRIVATE,
            room=self.room1,
            room_name=self.room1.key,
            started_at=timezone.now(),
        )
        Scene.objects.create(
            title="Secret Aftermath",
            status=Scene.Status.CLOSED,
            privacy=Scene.Privacy.VIEW_PRIVATE,
            room=self.room1,
            room_name=self.room1.key,
            started_at=timezone.now(),
            ended_at=timezone.now(),
        )

        html = self._index()

        self.assertNotIn("Secret Conclave", html)
        self.assertNotIn("Secret Aftermath", html)

    def test_index_shows_a_public_scene(self):
        """The other half of the previous test: the filter is not simply hiding everything."""
        from django.utils import timezone

        from evennia_scenes.models import Scene

        Scene.objects.create(
            title="Open Market Day",
            status=Scene.Status.ACTIVE,
            privacy=Scene.Privacy.PUBLIC,
            room=self.room1,
            room_name=self.room1.key,
            started_at=timezone.now(),
        )

        self.assertIn("Open Market Day", self._index())

    def test_index_hides_unpublished_lore(self):
        """Mirrors LoreListView: only PUBLISHED, non-archived entries are public."""
        from django.db.models import Max

        from evennia_lore.models import LoreEntry

        # entry_number is a required unique column with no default; the contrib
        # assigns it on the authoring path, which this test bypasses.
        next_number = (
            LoreEntry.objects.aggregate(Max("entry_number"))["entry_number__max"] or 0
        ) + 1
        LoreEntry.objects.create(
            entry_number=next_number,
            title="Draft Secret",
            body="...",
            status=LoreEntry.Status.DRAFT,
        )

        self.assertNotIn("Draft Secret", self._index())

    def test_index_hides_a_cancelled_event(self):
        """Mirrors CalendarListView's is_cancelled=False."""
        from datetime import timedelta

        from django.utils import timezone

        from evennia_calendar.models import CalendarEvent

        CalendarEvent.objects.create(
            title="Called Off",
            scheduled_time=timezone.now() + timedelta(days=1),
            is_cancelled=True,
        )

        self.assertNotIn("Called Off", self._index())

    def test_index_lists_the_in_game_only_contribs(self):
        """The systems widget is honest about the contribs with no web surface."""
        html = self._index()

        for app_label in ("evennia_rptracker", "evennia_posing", "evennia_social"):
            with self.subTest(contrib=app_label):
                self.assertIn(app_label, html)
        self.assertIn("in-game only", html)

    def test_index_survives_an_empty_database(self):
        """No widget raises, and each renders its own empty state.

        A freshly migrated game with nothing in it is the first thing an adopter
        sees, so it has to be a correct page rather than a stack trace.
        """
        from evennia_boards.models import Board
        from evennia_calendar.models import CalendarEvent
        from evennia_lore.models import LoreEntry
        from evennia_maps.models import MapPlane
        from evennia_plots.models import PlotThread
        from evennia_scenes.models import Scene

        for model in (Scene, LoreEntry, CalendarEvent, Board, PlotThread, MapPlane):
            model.objects.all().delete()

        html = self._index()

        self.assertIn("No scenes are running right now.", html)
        self.assertIn("Nothing on the calendar yet.", html)
        self.assertIn("No map planes exist yet.", html)
        self.assertIn("Nothing has happened here in the last month.", html)


@override_settings(ROOT_URLCONF=__name__)
class TestPhaseOneWebUi(SeededSandboxMixin, EvenniaTest):
    """Native page overrides, rendered templates, and their visibility seams."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    class HelpTopic:
        def __init__(self, key, category, body=""):
            self.key = key
            self.help_category = category
            self.entrytext = body

        def web_get_detail_url(self):
            return f"/help/{self.help_category.lower()}/{self.key.lower()}/"

        def web_get_admin_url(self):
            return "/admin/help/topic/"

    def _request(self, path_, user=None):
        from django.urls import resolve

        request = self.factory.get(path_, HTTP_ACCEPT="text/html")
        request.user = AnonymousUser() if user is None else user
        request.resolver_match = resolve(path_.split("?", 1)[0])
        # Evennia's general_context reads request.session for authenticated users.
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def _render(self, view, path_, user=None, **kwargs):
        response = view.as_view()(self._request(path_, user=user), **kwargs)
        response.render()
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _remove_permissions(self):
        for permission in self.account.permissions.all():
            self.account.permissions.remove(permission)

    def test_open_canvas_home_orders_live_widgets_before_the_welcome(self):
        from django.urls import reverse
        from web.website.views.index import SandboxIndexView

        html = self._render(SandboxIndexView, reverse("index"))

        self.assertEqual(html.count("<h1"), 1)
        self.assertLess(html.index("Happening Now"), html.index("Welcome to Evennia!"))
        self.assertLess(html.index("Recent Activity"), html.index("Welcome to Evennia!"))
        self.assertIn('id="main-content"', html)
        self.assertIn('href="#main-content"', html)

    def test_native_pages_render_and_have_explicit_empty_states(self):
        from django.urls import reverse
        from web.website.views.native import (
            SandboxChannelListView,
            SandboxCharacterListView,
            SandboxCharacterManageView,
            SandboxHelpListView,
        )

        rendered = (
            ("channels", SandboxChannelListView, "No public channels are available yet."),
            ("characters", SandboxCharacterListView, "No characters are available yet."),
            (
                "character-manage",
                SandboxCharacterManageView,
                "You have not created any characters yet.",
            ),
            ("help", SandboxHelpListView, "No help topics are available yet."),
        )
        for route_name, view_class, empty_message in rendered:
            with self.subTest(route=route_name):
                with mock.patch.object(view_class, "get_queryset", return_value=[]):
                    html = self._render(view_class, reverse(route_name), user=self.account)
                self.assertIn(empty_message, html)

    def test_native_pages_render_their_real_lists(self):
        from django.urls import reverse
        from web.website.views.native import (
            SandboxChannelListView,
            SandboxCharacterListView,
            SandboxCharacterManageView,
            SandboxHelpListView,
        )

        views = (
            ("help", SandboxHelpListView, "Help"),
            ("channels", SandboxChannelListView, "Channels"),
            ("characters", SandboxCharacterListView, "Characters"),
            ("character-manage", SandboxCharacterManageView, "Manage Characters"),
        )
        for route_name, view_class, expected_text in views:
            with self.subTest(route=route_name):
                html = self._render(view_class, reverse(route_name), user=self.account)
                self.assertIn(expected_text, html)

    def test_native_lists_page_and_keep_the_query(self):
        from django.urls import reverse
        from evennia.utils.create import create_channel, create_object
        from web.website.views.native import (
            SandboxChannelListView,
            SandboxCharacterListView,
            SandboxCharacterManageView,
            SandboxHelpListView,
        )

        for number in range(3):
            create_channel(f"Paged {number}", locks="listen:all()")
            char = create_object(Character, key=f"Paged {number}")
            self.account.characters.add(char)
        topics = {f"rule {n}": self.HelpTopic(f"rule {n}", "General", "a & b") for n in range(3)}
        for route, view, noun in (
            ("channels", SandboxChannelListView, "channels"),
            ("characters", SandboxCharacterListView, "characters"),
            ("character-manage", SandboxCharacterManageView, "characters"),
            ("help", SandboxHelpListView, "topics"),
        ):
            with (
                self.subTest(route=route),
                mock.patch.object(view, "paginate_by", 2),
                mock.patch(
                    "evennia.web.website.views.help.collect_topics",
                    return_value=(topics, {}, {}),
                ),
            ):
                html = self._render(view, f"{reverse(route)}?q=a+%26+b", user=self.account)
                self.assertIn('href="?q=a+%26+b&page=2"', html)
                self.assertRegex(html, rf"Page 1 of \d+ · \d+ {noun}")
                html = self._render(view, f"{reverse(route)}?q=a+%26+b&page=99", user=self.account)
                self.assertRegex(html, rf"Page (\d+) of \1 · \d+ {noun}")
                if route == "help":
                    self.assertIn("Page 2 of 2 · 3 topics", html)
                    self.assertIn("rule 2", html)

    def test_help_categories_filter_and_reach_every_page(self):
        from django.urls import reverse
        from web.website.views.native import SandboxHelpDetailView, SandboxHelpListView

        help_url = reverse("help")
        topics = {f"rule {n:02}": self.HelpTopic(f"rule {n:02}", "General") for n in range(25)}
        topics |= {f"myth {n:02}": self.HelpTopic(f"myth {n:02}", "Lore & Myth") for n in range(25)}
        topics["build-rule"] = self.HelpTopic("build-rule", "Building")
        with mock.patch(
            "evennia.web.website.views.help.collect_topics", return_value=(topics, {}, {})
        ):
            html = self._render(SandboxHelpListView, help_url)
            self.assertIn("Page 1 of 3 · 50 topics", html)
            self.assertNotIn("myth 00", html)
            # Listed although its topics are on a later page.
            self.assertIn('href="?category=Lore%20%26%20Myth"', html)
            self.assertNotIn("Building", html)

            html = self._render(SandboxHelpListView, f"{help_url}?category=lore+%26+myth")
            self.assertIn("Page 1 of 2 · 25 topics", html)
            self.assertIn("myth 00", html)
            self.assertNotIn("rule 00", html)
            self.assertIn('href="?category=lore+%26+myth&page=2"', html)
            self.assertIn('href="?category=General"', html)

            html = self._render(SandboxHelpListView, f"{help_url}?q=rule")
            self.assertIn('href="?q=rule&amp;category=General"', html)
            self.assertNotIn("Myth", html)

            # A hidden category reads the same as one that doesn't exist.
            for category in ("Building", "Nonesuch"):
                html = self._render(SandboxHelpListView, f"{help_url}?category={category}")
                self.assertIn("No help topics match this category.", html)
                self.assertNotIn("build-rule", html)
                self.assertNotIn(category, html)

            html = self._render(
                SandboxHelpDetailView,
                "/help/lore-myth/myth-00/",
                category="Lore & Myth",
                topic="myth 00",
            )
            self.assertIn(f'href="{help_url}?category=Lore%20%26%20Myth"', html)

    def test_help_search_aliases_comms_and_hides_restricted_categories(self):
        from django.http import Http404
        from django.urls import reverse
        from web.website.views.native import SandboxHelpDetailView, SandboxHelpListView

        comms = self.HelpTopic("@dig", "Comms", "A unique queryable help phrase.")
        building = self.HelpTopic("build-rule", "Building", "A private builder phrase.")
        topics = ({"@dig": comms, "build-rule": building}, {}, {})
        help_url = reverse("help")

        with mock.patch(
            "evennia.web.website.views.help.collect_topics",
            return_value=topics,
        ):
            html = self._render(SandboxHelpListView, f"{help_url}?q=unique+queryable")
            self.assertIn("Communication", html)
            self.assertIn("@dig", html)
            self.assertEqual(html.count('id="help-category-communication"'), 1)
            self.assertNotIn("Building", html)
            self.assertNotIn("private builder phrase", html)

            key_search = self._render(SandboxHelpListView, f"{help_url}?q=%40dig")
            self.assertIn("@dig", key_search)

            with self.assertRaises(Http404):
                SandboxHelpDetailView.as_view()(
                    self._request("/help/building/build-rule/"),
                    category="building",
                    topic="build-rule",
                )

    def test_help_detail_preserves_command_spelling_and_separates_admin_access(self):
        from django.urls import reverse
        from web.website.views.native import SandboxHelpDetailView

        topic = self.HelpTopic("@dig", "Comms", "A literal command topic.")
        topics = ({"@dig": topic}, {}, {})
        detail_url = reverse(
            "help-entry-detail",
            kwargs={"category": "comms", "topic": "dig"},
        )

        self._remove_permissions()
        self.account.is_staff = False
        with mock.patch(
            "evennia.web.website.views.help.collect_topics",
            return_value=topics,
        ):
            html = self._render(
                SandboxHelpDetailView,
                detail_url,
                user=self.account,
                category="comms",
                topic="dig",
            )
        self.assertIn('<h1 id="help-topic-heading">@dig</h1>', html)
        self.assertNotIn("@Dig", html)
        self.assertNotIn("/admin/help/topic/", html)

        self.account.is_staff = True
        with mock.patch(
            "evennia.web.website.views.help.collect_topics",
            return_value=topics,
        ):
            html = self._render(
                SandboxHelpDetailView,
                detail_url,
                user=self.account,
                category="comms",
                topic="dig",
            )
        self.assertIn("/admin/help/topic/", html)

    def test_command_help_keeps_its_lines_without_the_source_indent(self):
        from evennia.commands.command import Command
        from web.website.views.native import SandboxHelpDetailView

        class CmdPaged(Command):
            """
            Turn a page.

            Usage:
              paged <page>
            """

            key = "paged"

        with mock.patch(
            "evennia.web.website.views.help.collect_topics",
            return_value=({"paged": CmdPaged()}, {}, {}),
        ):
            html = self._render(
                SandboxHelpDetailView, "/help/general/paged/", category="general", topic="paged"
            )
        # Bootstrap's text-wrap class would join the lines.
        self.assertIn(
            '<pre class="mt-3 sandbox-help-text">Turn a page.\n\n'
            "Usage:\n  paged &lt;page&gt;</pre>",
            html,
        )

    def test_django_staff_flag_does_not_replace_builder_lock(self):
        from django.urls import reverse
        from web.website.nav import build_menu
        from web.website.views.index import SandboxIndexView

        self._remove_permissions()
        self.account.is_staff = True
        request = self._request("/", user=self.account)
        self.assertEqual(build_menu(request)["account"]["staff"], [])

        self.account.permissions.add("Builder")
        self.account.is_staff = False
        request.user = self.account
        staff_links = build_menu(request)["account"]["staff"]
        self.assertEqual(
            [link["label"] for link in staff_links],
            ["Staff dashboard", "Lore Queue", "All Jobs", "Plot Arcs"],
        )

        html = self._render(SandboxIndexView, reverse("index"), user=self.account)
        self.assertIn("Lore Queue", html)
        self.assertNotIn('href="/admin/"', html)

    def test_web_staff_lock_keeps_evennias_superuser_bypass(self):
        from web.website.nav import build_menu

        self._remove_permissions()
        self.account.is_staff = False
        self.account.is_superuser = True
        self.account.locks.cache_lock_bypass(self.account)

        staff_links = build_menu(self._request("/", user=self.account))["account"]["staff"]
        self.assertEqual(
            [link["label"] for link in staff_links],
            ["Staff dashboard", "Lore Queue", "All Jobs", "Plot Arcs"],
        )

    def test_channel_list_filters_mudinfo_even_when_its_case_differs(self):
        from django.urls import reverse
        from evennia.comms.models import ChannelDB
        from web.website.views.native import SandboxChannelListView

        mudinfo = ChannelDB.objects.create_channel(key="mUdInFo")
        public = ChannelDB.objects.create_channel(key="Public Phase One")
        self.addCleanup(mudinfo.delete)
        self.addCleanup(public.delete)

        with override_settings(CHANNEL_MUDINFO={"key": "MudInfo"}):
            html = self._render(SandboxChannelListView, reverse("channels"))
        self.assertNotIn("mUdInFo", html)
        self.assertIn("Public Phase One", html)

    def test_api_root_and_webclient_shell_render_game_overrides(self):
        from pathlib import Path

        from django.contrib.staticfiles import finders
        from django.urls import resolve, reverse

        api_response = resolve("/api/v1/").func(self._request("/api/v1/", user=self.account))
        api_response.render()
        self.assertEqual(api_response.status_code, 200)
        self.assertIn("Contrib Sandbox API", api_response.content.decode())

        client_path = reverse("webclient:index")
        client_response = resolve(client_path).func(self._request(client_path, user=self.account))
        self.assertEqual(client_response.status_code, 200)
        client_html = client_response.content.decode()
        self.assertIn("Back to site", client_html)
        self.assertIn("webclient/css/custom.css", client_html)
        self.assertIn("webclient/js/plugins/goldenlayout_default_config.js", client_html)

        custom_css = finders.find("webclient/css/custom.css")
        layout_config = finders.find("webclient/js/plugins/goldenlayout_default_config.js")
        static_root = Path(settings.GAME_DIR) / "web" / "static"
        self.assertEqual(Path(custom_css).resolve(), static_root / "webclient/css/custom.css")
        self.assertEqual(
            Path(layout_config).resolve(),
            static_root / "webclient/js/plugins/goldenlayout_default_config.js",
        )


@override_settings(ROOT_URLCONF=__name__)
class TestPresentWebSeams(SeededSandboxMixin, EvenniaTest):
    character_typeclass = Character
    room_typeclass = Room

    def request(self, path, user=None):
        request = RequestFactory().get(path)
        request.user = user if user is not None else AnonymousUser()
        request.session = import_module(settings.SESSION_ENGINE).SessionStore()
        return request

    def test_activity_feed_marks_only_rendered_board_placeholders_after_final_limit(self):
        from datetime import timedelta

        from django.apps import apps
        from django.utils import timezone

        if not apps.is_installed("evennia_social") or not apps.is_installed("evennia_boards"):
            self.skipTest("requires the optional Social and Boards integrations")
        from web.website.views.index import SandboxIndexView

        from evennia_boards.models import Board, Post, PostReadReceipt
        from evennia_social import ignore

        self.account.permissions.clear()
        self.account.is_superuser = False
        self.account.save()
        self.char1.permissions.clear()
        ignore.clear(self.account)
        ignore.set_entry(self.account, self.char2)
        board = Board.objects.create(name="Feed privacy", board_type=Board.BoardType.OOC)
        older = Post.create_post(
            board=board,
            author=self.char2,
            title="FEED SECRET OUTSIDE LIMIT",
            content="hidden feed body",
        )
        now = timezone.now()
        Post.objects.filter(pk=older.pk).update(created_at=now - timedelta(hours=1))
        for number in range(10):
            post = Post.create_post(
                board=board,
                author=self.char1,
                title=f"Feed item {number}",
                content="visible feed body",
            )
            Post.objects.filter(pk=post.pk).update(created_at=now - timedelta(seconds=number))

        response = SandboxIndexView.as_view()(self.request("/", self.account))
        self.assertFalse(PostReadReceipt.objects.filter(account=self.account, post=older).exists())
        response.render()
        self.assertNotIn("FEED SECRET OUTSIDE LIMIT", response.content.decode())
        self.assertFalse(PostReadReceipt.objects.filter(account=self.account, post=older).exists())

        shown = Post.create_post(
            board=board,
            author=self.char2,
            title="FEED SECRET SHOWN",
            content="also hidden",
        )
        Post.objects.filter(pk=shown.pk).update(created_at=now + timedelta(hours=1))
        response = SandboxIndexView.as_view()(self.request("/", self.account))
        self.assertFalse(PostReadReceipt.objects.filter(account=self.account, post=shown).exists())
        response.render()
        self.assertIn("[A post by an ignored player.]", response.content.decode())
        self.assertNotIn("FEED SECRET SHOWN", response.content.decode())
        # A post's activity row opens that post's page.
        self.assertIn(f'href="/boards/{board.pk}/posts/{shown.pk}/"', response.content.decode())
        self.assertTrue(PostReadReceipt.objects.filter(account=self.account, post=shown).exists())

    def test_home_and_map_link_to_readable_seeded_live_scene(self):
        from django.urls import reverse
        from web.website.views.index import SandboxIndexView

        from evennia_maps.models import MapPlane
        from evennia_maps.views import PlaneMapView
        from evennia_scenes.models import Scene
        from world.sandbox import content

        scene = Scene.objects.get(title="Kickoff Rehearsal")
        destination = reverse("evennia_scenes:scene-detail", args=[scene.pk])
        home = SandboxIndexView.as_view()(self.request("/"))
        home.render()
        self.assertIn(f'href="{destination}"', home.content.decode())
        plane = MapPlane.objects.get(name=content.PLANE_NAME)
        response = PlaneMapView.as_view()(self.request("/map/"), pk=plane.pk)
        response.render()
        self.assertIn(f'href="{destination}"', response.content.decode())
        self.assertIn("Live: Kickoff Rehearsal", response.content.decode())

    def test_recent_connections_empty_state_renders(self):
        from evennia.objects.models import ObjectDB
        from web.website.views.index import SandboxIndexView

        # Puppeting the test character records it as seen.
        for character in ObjectDB.objects.get_by_attribute(key="sandbox_last_seen"):
            character.attributes.remove("sandbox_last_seen")
        response = SandboxIndexView.as_view()(self.request("/"))
        response.render()
        self.assertIn("No one has connected recently", response.content.decode())

    def test_character_activity_concept_and_hidden_character(self):
        from django.utils import timezone
        from web.website.views.native import SandboxCharacterListView

        self.char1.profile_role = "An archivist."
        self.char1.attributes.add("sandbox_last_seen", timezone.now())
        self.char2.locks.add("view:false()")
        with mock.patch.object(self.char1.sessions, "count", return_value=1):
            response = SandboxCharacterListView.as_view()(
                self.request("/characters/", self.account)
            )
            response.render()
        html = response.content.decode()
        self.assertIn("An archivist.", html)
        self.assertIn("Online</span>", html)
        self.assertNotIn(self.char2.key + "</a>", html)
        response = SandboxCharacterListView.as_view()(self.request("/characters/", self.account))
        response.render()
        self.assertIn("Offline</span>", response.content.decode())
        self.assertIn("Last seen:", response.content.decode())

    def test_seeded_content_varies_and_has_real_authors_tags_and_participants(self):
        from evennia_boards.models import Board, Post
        from evennia_lore.models import LoreEntry
        from evennia_scenes.models import Scene
        from world.sandbox import content

        scenes = Scene.objects.filter(title__in=[spec["title"] for spec in content.SCENES])
        self.assertGreater(len({scene.log_entries.count() for scene in scenes}), 1)
        self.assertTrue(any(scene.participants.count() >= 2 for scene in scenes))
        self.assertTrue(any(scene.log_entries.count() == 0 for scene in scenes))
        for board in Board.objects.filter(name__in=[spec["name"] for spec in content.BOARDS]):
            self.assertTrue(Post.objects.filter(board=board, author__isnull=False).exists())
        for entry in LoreEntry.objects.filter(
            title__in=[spec["title"] for spec in content.LORE_ENTRIES]
        ):
            self.assertIsNotNone(entry.author)
            self.assertTrue(entry.tags.exists())
