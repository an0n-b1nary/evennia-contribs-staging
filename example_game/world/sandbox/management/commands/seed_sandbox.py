"""
Management command: seed_sandbox

Idempotent content-only reset: purges everything this command previously
created, then rebuilds a default world touching every installed contrib, so a
fresh sandbox has populated data to test against immediately.

Does NOT touch player accounts/characters; tagged demo characters are rebuilt.
See scripts/reset_to_golden.sh for a
full wipe-to-default (accounts included).

**No prose lives here.** Every player-visible string comes from
world/sandbox/content.py, keyed by a stable slug. That split exists because
the two halves have different lifetimes: names are identity to the purge
below, prose is not.

The world has two halves
------------------------
- **The OOC wing** (content.OOC_ROOMS) — a hub and seven spokes, one per
  command family, each with a plaque naming its commands. Typed
  ``room_type="ooc"``, which settings.MAPS_UNMAPPABLE_ROOM_TYPES declares
  off-map, and joined by *direction-less* exits. Belt and braces on purpose:
  the flavor exits keep the wing out of layout.plan() (a read path), the room
  type keeps it out of the auto-placement listener (a write path a flavor exit
  stops protecting the moment somebody digs a real direction).
- **The IC world** (content.IC_ROOMS) - mapped, region-membered, no plaques.
  Reached through the single direction-less boundary exit from the hub.
  Seventeen rooms on three planes: a nine-room surface, a four-room undercroft
  one elevation down in the same zstack, and a four-room standalone interior
  reached through a portal. Almost every coordinate is *derived* rather than
  written - see _create_map() - and the handful of deliberate exceptions all
  exist to give some read-only map tool something to report. content.py's
  "Deliberate map defects" section is the index of those.

Three rooms outlive a purge
---------------------------
Evennia objects are purged by tag ("sandbox_default", category "sandbox") via
search_tag, then recreated — Evennia's batch processors are not idempotent on
their own, so this command does the purge/rebuild itself rather than replaying
a .ev/.py batch file. Rooms carrying STABLE_TAG instead are re-dressed in
place, never deleted:

- **The Arrival Hall** is dbref #2. settings.START_LOCATION and DEFAULT_HOME
  must hold *dbrefs* — Evennia resolves them with ObjectDB.objects.get_id(),
  which does not take names — so a hall created fresh each run would move out
  from under them and strand every new character. Limbo #2 is made once by
  `evennia migrate` and never deleted, so it is the one dbref stable across
  both a reseed and a golden-DB restore. See _spawn_room().
- **The Drafting Room** survives so that rooms a playtester digs off it, and
  the scratch-plane tiles those rooms hold, stay reachable. Purging it would
  cascade its exits away and orphan every room built through it, which would
  make a liar of the room's own plaque.
- **The scratch plane** (content.DRAFTING_PLANE_NAME) is get_or_create'd rather
  than purged, for the same reason: deleting the plane cascades to every tile
  on it, including the playtester's.

Non-Evennia (plain Django) content - boards, posts, calendar events, lore
entries, plot threads/arcs, regions, the IC planes, scenes - has no tag
mechanism, so it is purged by the fixed names in content.py before being
recreated.

Usage:
    evennia seed_sandbox
    evennia seed_sandbox --dry-run
"""

from django.core.management.base import BaseCommand, CommandError

from world.sandbox import content

SANDBOX_TAG = "sandbox_default"
SANDBOX_TAG_CATEGORY = "sandbox"

# Rooms that are re-dressed rather than rebuilt. Same category, different tag,
# so one search_tag call finds each set and neither can drift from the other.
STABLE_TAG = "sandbox_stable"

# Slugs of the rooms carrying STABLE_TAG. See the module docstring for why each
# one earns its exemption.
STABLE_ROOM_SLUGS = (content.ARRIVAL_SLUG, "drafting")

# Names used to purge the plain-Django rows. Derived from content.py rather
# than restated, so renaming something there cannot leave an orphan here.
BOARD_NAMES = [board["name"] for board in content.BOARDS] + [content.TOPIC_DEMO_BOARD_NAME]
LORE_TITLES = [entry["title"] for entry in content.LORE_ENTRIES]
SCENE_TITLES = [scene["title"] for scene in content.SCENES]
PLOT_ARC_NAME = content.PLOT_ARC["name"]
PLOT_THREAD_NAME = content.PLOT_THREAD["name"]
PLOT_NAMES = (PLOT_THREAD_NAME, content.PLOT_PRELUDE["name"], content.PLOT_QUIET["name"])
CALENDAR_EVENT_TITLES = [event["title"] for event in content.CALENDAR_EVENTS]
REGION_NAMES = [region["name"] for region in content.REGIONS]

# The three IC planes. The scratch plane is deliberately not in this list -
# see _purge().
PLANE_NAMES = [name for name, _zstack, _elev, _desc in content.IC_PLANES]
PLANE_NAME = content.PLANE_NAME

# The OOC hub, which settings.OOC_ROOM_DBREF names *by name* (evennia_social
# resolves it with search_object, which matches names as well as dbrefs).
OOC_ROOM_NAME = content.OOC_ROOMS_BY_SLUG[content.ARRIVAL_SLUG].name

# Room typing. Everything in the OOC wing is "ooc"; everything in the IC world
# is "ic". The map, the region and evennia_rptracker all read this attribute,
# and MAPS_UNMAPPABLE_ROOM_TYPES turns the first list into an enforced rule.
OOC_ROOM_NAMES = tuple(room.name for room in content.OOC_ROOMS)
IC_ROOM_NAMES = tuple(room.name for room in content.IC_ROOMS)

# Rooms that take a tile somewhere in the IC world: every IC room except the
# ones content.py deliberately leaves off the map. Tests count against this
# rather than against every room, so "not every room is mapped" stays an
# asserted property instead of an off-by-one.
MAPPED_ROOM_NAMES = [
    room.name for room in content.IC_ROOMS if room.slug not in content.UNMAPPED_SLUGS
]

# The room the overworld grid is anchored on: the one tile placed by hand,
# from which layout.plan() derives the rest.
ORIGIN_ROOM_NAME = content.IC_ROOMS_BY_SLUG[content.MAP_ORIGIN_SLUG].name


class Command(BaseCommand):
    help = "Idempotent content-only reset: purge + rebuild the sandbox's default world."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Report what would be purged/created without writing anything.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        # Django passes verbosity to every management command; honouring it
        # keeps the sandbox tests (which run this command for real, once per
        # test class; see world/sandbox/seeding.py) from burying the test
        # output in seed reports.
        self.quiet = options.get("verbosity", 1) == 0
        mode = "DRY RUN" if dry_run else "LIVE"
        self._say(self.style.NOTICE(f"seed_sandbox [{mode}]"))

        purged = self._purge(dry_run)
        self._say(f"Purged: {purged}")

        if dry_run:
            self._say(self.style.WARNING("[DRY RUN] Skipping rebuild."))
            return

        created = self._rebuild()
        from world.sandbox.notices_seed import seed_subject_templates

        seed_subject_templates(reset=True)
        self._say(self.style.SUCCESS(f"Created: {created}"))

    def _say(self, message):
        if not self.quiet:
            self.stdout.write(message)

    # ------------------------------------------------------------------
    # Purge
    # ------------------------------------------------------------------

    def _purge(self, dry_run):
        from django.apps import apps
        from evennia.comms.models import ChannelDB
        from evennia.utils.search import search_tag

        counts = {}
        for channel in ChannelDB.objects.filter(db_key="IC RP"):
            if channel.tags.has(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY):
                counts["ic_channel"] = 1
                if not dry_run:
                    channel.delete()

        objs = search_tag(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY)
        if apps.is_installed("evennia_rptracker"):
            from evennia_rptracker.models import RPSession

            # Before the objects go: the session's character link is SET_NULL,
            # so afterwards nothing would find the seeded sessions. Deleting
            # a session cascades to its partners and scene links.
            sessions = RPSession.objects.filter(character_id__in=[obj.pk for obj in objs])
            counts["rp_sessions"] = sessions.count()
            if not dry_run:
                sessions.delete()
        if apps.is_installed("evennia_rp_crafting") and not dry_run:
            from django.utils import timezone

            from evennia_rp_crafting.models import FixtureInstallation, RoomLayer

            demo_ids = [obj.pk for obj in objs]
            FixtureInstallation.objects.filter(craft__item_id__in=demo_ids, active=True).update(
                active=False, removed_at=timezone.now()
            )
            RoomLayer.objects.filter(craft__item_id__in=demo_ids, cleared_at__isnull=True).update(
                cleared_at=timezone.now()
            )
        if apps.is_installed("evennia_economy"):
            # Close demo-owned stalls before rebuilding their owners or market.
            # Player-owned stalls in rooms being rebuilt need explicit staff recovery.
            from django.db.models import Q

            from evennia_economy.models import Storefront
            from evennia_economy.stalls import recover

            stores = Storefront.objects.filter(status="open").filter(
                Q(owner_id__in=[o.pk for o in objs]) | Q(room_id__in=[o.pk for o in objs])
            )
            counts["stalls"] = stores.count()
            if not dry_run:
                for store in stores:
                    recover(store.pk)
        if apps.is_installed("evennia_rp_contest"):
            from django.db.models import Q
            from django.utils import timezone

            from evennia_rp_contest.models import Challenge, OpposedInvitation

            demo_ids = [obj.pk for obj in objs]
            challenges = Challenge.all_objects.filter(room_id__in=demo_ids)
            counts["rp_challenges"] = challenges.count()
            if not dry_run:
                challenges.delete()
            invitations = OpposedInvitation.objects.filter(
                Q(room_id__in=demo_ids)
                | Q(challenger_id__in=demo_ids)
                | Q(challenged_id__in=demo_ids),
                status=OpposedInvitation.Status.PENDING,
            )
            counts["rp_opposed_expired"] = invitations.count()
            if not dry_run:
                invitations.update(status=OpposedInvitation.Status.EXPIRED, ended_at=timezone.now())
        from evennia_plots.models import PlotThread
        from world.sandbox.notices_seed import plot_demo_ids, prune_follow_demo

        # Find opt-in example plots while their tagged requester still exists.
        # Deleting a plot cascades to its owners, threads and notice receipts.
        demo_plots = PlotThread.objects.filter(pk__in=plot_demo_ids())
        counts["plot_notice_examples"] = demo_plots.count()
        if not dry_run:
            prune_follow_demo(demo_plots)
            demo_plots.delete()
        counts["evennia_objects"] = len(objs)
        if not dry_run:
            # Deleting a room cascades to its contents (exits, plain
            # objects). Evennia doesn't null out an already-deleted
            # instance's pk — it monkey-patches .delete() to raise
            # ObjectDoesNotExist instead — so tolerate that rather than
            # trying to detect it beforehand.
            import contextlib

            from django.core.exceptions import ObjectDoesNotExist
            from evennia.objects.objects import DefaultRoom

            non_rooms = [obj for obj in objs if not obj.is_typeclass(DefaultRoom, exact=False)]
            rooms = [obj for obj in objs if obj.is_typeclass(DefaultRoom, exact=False)]
            for obj in non_rooms + rooms:
                with contextlib.suppress(ObjectDoesNotExist):
                    obj.delete()

        from evennia_boards.models import Board

        # Board names are unique whatever their case, so a seeded board renamed
        # only by case would block the rebuild. So would an archived one.
        names = {name.casefold() for name in BOARD_NAMES}
        boards = Board.all_objects.filter(
            pk__in=[
                pk
                for pk, name in Board.all_objects.values_list("pk", "name")
                if name.casefold() in names
            ]
        )
        counts["boards"] = boards.count()
        if not dry_run:
            boards.delete()  # cascades to Post/PostVersion

        from evennia_calendar.models import CalendarEvent

        events = CalendarEvent.objects.filter(title__in=CALENDAR_EVENT_TITLES)
        counts["calendar_events"] = events.count()
        if not dry_run:
            events.delete()

        from evennia_lore.models import LoreEntry

        entries = LoreEntry.all_objects.filter(title__in=LORE_TITLES)
        counts["lore_entries"] = entries.count()
        if not dry_run:
            entries.delete()

        from evennia_plots.models import PlotArc, PlotThread

        # Deleting a plot cascades to its owners and threads.
        threads = PlotThread.objects.filter(name__in=PLOT_NAMES)
        counts["plot_threads"] = threads.count()
        if not dry_run:
            threads.delete()

        arcs = PlotArc.objects.filter(name=PLOT_ARC_NAME)
        counts["plot_arcs"] = arcs.count()
        if not dry_run:
            arcs.delete()

        # all_objects (not objects): both models are AbstractArchived, whose
        # default manager hides archived rows — a previously-archived seed
        # region or plane would otherwise survive the purge and then collide
        # with the rebuild's unique name.
        from evennia_regions.models import Region

        regions = Region.all_objects.filter(name__in=REGION_NAMES)
        counts["regions"] = regions.count()
        if not dry_run:
            regions.delete()  # cascades to RegionMembership

        from evennia_maps.models import MapPlane

        # The three IC planes only. The scratch plane is deliberately absent:
        # deleting it cascades to every tile on it, and the tiles a playtester
        # earned by digging off the Drafting Room are exactly what a content
        # reset promises to leave alone.
        planes = MapPlane.all_objects.filter(name__in=PLANE_NAMES)
        counts["map_planes"] = planes.count()
        if not dry_run:
            planes.delete()  # cascades to RoomTile

        if apps.is_installed("evennia_scenes"):
            from evennia_scenes.models import Scene

            scenes = Scene.all_objects.filter(title__in=SCENE_TITLES)
            counts["scenes"] = scenes.count()
            if not dry_run:
                scenes.delete()

        return counts

    # ------------------------------------------------------------------
    # Rebuild
    # ------------------------------------------------------------------

    def _rebuild(self):
        counts = {}
        self._archive_channel_logs()
        self._create_guest_wing()
        self._archive_channel_logs()
        self._create_moderation_demo()
        from django.apps import apps

        if apps.is_installed("evennia_rptracker"):
            from evennia.comms.models import ChannelDB
            from evennia.utils.create import create_channel

            if ChannelDB.objects.filter(db_key="IC RP").exists():
                raise ValueError("Unowned channel already uses the demonstration IC RP name")
            channel = create_channel(
                "IC RP",
                typeclass="evennia_rptracker.typeclasses.ICChannel",
                desc="Generic in-character channel; active speakers earn channel-session XP.",
            )
            channel.tags.add(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY)
            counts["ic_channel"] = 1
        authors = self._seed_characters()
        rooms = self._create_rooms()
        counts["places"] = self._create_places(rooms)
        from evennia.utils.create import create_object
        from evennia.utils.search import search_tag

        guest_lounge = next(iter(search_tag("start", category="guest")))
        create_object(
            "typeclasses.exits.Exit",
            key="guests",
            location=rooms[content.ARRIVAL_SLUG],
            destination=guest_lounge,
        )
        from evennia.objects.models import ObjectDB

        # The lounge outlives reseeding, so its return exit must follow the hub.
        for exit_obj in ObjectDB.objects.filter(db_location=guest_lounge, db_key="players"):
            exit_obj.delete()
        create_object(
            "typeclasses.exits.Exit",
            key="players",
            location=guest_lounge,
            destination=rooms[content.ARRIVAL_SLUG],
        )
        counts["rooms"] = len(rooms)
        counts["exits"] = self._create_exits(rooms)
        counts["objects"] = self._create_plaques(rooms)
        counts["boards"] = self._create_boards(authors)
        events = self._create_calendar_events(authors)
        counts["calendar_events"] = len(events)
        entries = self._create_lore(authors)
        counts["lore_entries"] = len(entries)
        counts["plot_arcs"], counts["plot_threads"] = self._create_plot()

        # Regions and maps come after the rooms and exits they describe, and
        # before the scenes/links that light the tile overlays.
        regions = self._create_regions(rooms)
        counts["regions"] = len(regions)
        counts["region_memberships"] = sum(r.memberships.count() for r in regions.values())
        counts["map_tiles"] = self._create_map(rooms)
        counts["scratch_tiles"] = self._create_scratch_plane(rooms)
        counts["private_preview_tiles"] = self._create_private_preview(authors)
        from django.apps import apps

        if apps.is_installed("evennia_building"):
            from world.sandbox.building_seed import seed as seed_building

            counts.update(seed_building(rooms[content.IC_ENTRY_SLUG]))
        scenes = self._create_scenes(rooms, authors)
        counts["scenes"] = len(scenes)
        counts["rp_sessions"] = self._seed_rp_sessions(rooms, authors)
        from evennia_plots.activity import suppress_fixture_activity

        with suppress_fixture_activity():
            counts["overlay_links"] = self._link_overlays(regions, entries, events, scenes)
            counts["plots"], counts["story_threads"] = self._create_plot_threads(authors)
        counts.update(self._create_rp_playground(rooms, authors))
        from django.apps import apps

        if apps.is_installed("evennia_rp_resources"):
            from evennia_rp_resources.catalog import seed_catalog
            from evennia_rp_resources.services import grant

            counts["resources"] = len(seed_catalog(update=True))
            for author in authors:
                grant(author, "timber", 3, "staff", note="Sandbox demonstration stores")
        if apps.is_installed("evennia_economy"):
            from evennia.utils.create import create_object

            from evennia_economy.services import credit
            from evennia_economy.stalls import claim, list_stock

            for author in authors:
                credit(author, 200, note="Sandbox demonstration purse")
            counts["purses"] = len(authors)
            market = rooms["market"]
            market.tags.add("market", category="rp_economy")
            market.db.rp_economy_stall_slots = 8
            owner = authors[0]
            original_room = owner.location
            owner.location = market
            store = claim(owner, name=content.MARKET_STALL_NAME)
            store.description = content.MARKET_STALL_DESC
            store.save(update_fields=["description"])
            stock = create_object(
                "typeclasses.objects.Object",
                key=content.MARKET_STOCK_NAME,
                location=owner,
                tags=[(SANDBOX_TAG, SANDBOX_TAG_CATEGORY)],
            )
            list_stock(owner, store.pk, [{"kind": "item", "key": str(stock.pk), "quantity": 1}], 10)
            if apps.is_installed("evennia_rp_resources"):
                list_stock(
                    owner, store.pk, [{"kind": "resource", "key": "timber", "quantity": 1}], 5
                )
            owner.location = original_room
            counts["stalls"] = 1
            if apps.is_installed("evennia_building") and apps.is_installed("evennia_rp_resources"):
                from world.sandbox.m6 import seed as seed_m6

                counts.update(seed_m6(market))
        if apps.is_installed("evennia_rp_crafting"):
            counts.update(self._create_crafting(authors, rooms))
        counts.update(self._create_lore_items(authors, rooms, entries))
        if apps.is_installed("evennia_npcs"):
            counts.update(self._create_npcs(authors, rooms))
        if apps.is_installed("evennia_jobs"):
            from evennia.server.models import ServerConfig

            from evennia_jobs.models import Job
            from evennia_jobs.review import submit_request

            # Store the demo's identity, so a player using the same title is safe.
            previous_id = ServerConfig.objects.conf("sandbox_request_demo_id")
            if previous_id is not None:
                Job.objects.filter(pk=previous_id).delete()
            submission = submit_request(
                author=authors[-1],
                form_key="build",
                title=content.REQUEST_DEMO_TITLE,
                answers=content.REQUEST_DEMO_ANSWERS,
            )
            ServerConfig.objects.conf("sandbox_request_demo_id", submission.job_id)
            counts["request_proposals"] = 1
        return counts

    def _create_lore_items(self, authors, rooms, entries):
        from django.apps import apps

        from evennia_lore.items import create_tome
        from evennia_lore.models import LoreAcquisition
        from world.sandbox import crafting

        owner = authors[-1]
        lore = next(iter(entries.values()))
        LoreAcquisition.objects.get_or_create(
            entry=lore, character=owner, defaults={"character_name": owner.key, "source": "seed"}
        )
        had_builder = owner.permissions.check("Builder")
        owner.permissions.add("Builder")
        try:
            tome = create_tome(
                owner,
                crafting.TOME_NAME,
                "An old chronicle with two authored pages.",
                [
                    {"title": "The Market", "text": "Traders once met beside the well."},
                    {"title": "A Local Tradition", "text": "A short account of a local tradition."},
                ],
                [{"entry": lore.pk, "page": 2}],
            )
        finally:
            if not had_builder:
                owner.permissions.remove("Builder")
        self._tag(tome)
        tome.move_to(rooms["market"], quiet=True)
        if apps.is_installed("evennia_rp_crafting"):
            from evennia_rp_crafting.services import craft
            from evennia_rp_resources.services import grant

            grant(owner, "timber", 3, "staff", note="Sandbox annotated guide")
            book = craft(
                owner,
                "writing",
                "readable",
                crafting.LORE_BOOK_NAME,
                "A guide with a small sign worked into its cover.",
                {
                    "pages": [
                        {"title": "Preface", "text": "An introduction to the market."},
                        {"title": "Tradition", "text": "A local tradition is described here."},
                    ]
                },
                {"timber": 3},
                facets={
                    "lore_citations": [{"entry": lore.pk, "page": 2}],
                    "lore_recognition": [
                        {"entry": lore.pk, "text": "A familiar sign is worked into the cover."}
                    ],
                },
            )
            self._tag(book)
            book.move_to(rooms["market"], quiet=True)
        return {"lore_tomes": 1}

    def _create_npcs(self, authors, rooms):
        from evennia_npcs import services
        from evennia_npcs.models import NPCBlueprint, NPCPermission
        from evennia_rp_rules.ruleset import get_ruleset

        owner = authors[0]
        original = owner.location
        owner.location = rooms["market"]
        for spec in content.NPCS:
            blueprint = NPCBlueprint.objects.filter(name=spec["name"]).first()
            if blueprint is None:
                blueprint = services.create_blueprint(
                    owner, **spec, stat_block={key: "B" for key in get_ruleset().stats}
                )
            else:
                # Rebind demo definitions after their old tagged authors were
                # purged. Player-created NPCs and their history are untouched.
                blueprint.creator = owner
                blueprint.creator_name = owner.key
                blueprint.description = spec["description"]
                blueprint.stat_block = {key: "B" for key in get_ruleset().stats}
                blueprint.archived = False
                blueprint.save()
                blueprint.permissions.filter(level="owner").delete()
                NPCPermission.objects.update_or_create(
                    blueprint=blueprint,
                    holder=owner,
                    defaults={"holder_name": owner.key, "level": "owner"},
                )
            record = services.spawn(owner, blueprint)
            record.spawned_object.tags.add(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY)
        owner.location = original
        return {"npc_blueprints": len(content.NPCS), "npc_spawns": len(content.NPCS)}

    def _create_crafting(self, authors, rooms):
        from django.apps import apps

        from evennia_rp_crafting.catalog import seed_catalog
        from evennia_rp_crafting.services import craft, unlock
        from evennia_rp_resources.services import grant
        from world.sandbox import crafting

        owner = authors[-1]
        counts = {"crafting_niches": len(seed_catalog(update=True))}
        grant(owner, "timber", 35, "staff", note="Sandbox Workshop inputs")
        self._seed_patterns(owner)
        if apps.is_installed("evennia_economy"):
            from evennia_economy.services import credit

            credit(owner, 1200, note="Sandbox Workshop investment")
        unlock(owner, "writing", {"timber": 3})
        book = craft(
            owner,
            "writing",
            "readable",
            crafting.BOOK_NAME,
            crafting.BOOK_DESC,
            {"text": crafting.BOOK_TEXT},
            {"timber": 4},
            facets={"details": crafting.BOOK_DETAILS, "senses": crafting.BOOK_SENSES},
        )
        paged_book = craft(
            owner,
            "writing",
            "readable",
            crafting.PAGED_BOOK_NAME,
            "A bound travel book with two titled pages.",
            {"pages": crafting.BOOK_PAGES},
            {"timber": 2},
        )
        from evennia_rp_crafting.readables import copy_book, write

        journal = craft(
            owner,
            "writing",
            "readable",
            crafting.JOURNAL_NAME,
            "A field journal with room for three entries.",
            {"journal": 3},
            {"timber": 3},
        )
        write(owner, journal, "At the well", "The first stalls opened beside the well.")
        edition = copy_book(
            owner,
            journal,
            "writing",
            crafting.EDITION_NAME,
            "A fixed copy of the journal's first entry.",
            {"timber": 1},
        )
        letter = craft(
            owner,
            "writing",
            "readable",
            crafting.LETTER_NAME,
            "A folded letter addressed to the market keeper.",
            {"text": crafting.LETTER_TEXT},
            {"timber": 1},
            facets={"letter": {"addressee": "The Market Keeper"}},
        )
        items = [book, paged_book, journal, edition, letter]
        items.append(
            craft(
                owner,
                "writing",
                "readable",
                crafting.PLACARD_NAME,
                crafting.PLACARD_DESC,
                {"text": crafting.PLACARD_TEXT},
                {"timber": 1},
                pattern="market-lettering",
            )
        )
        if apps.is_installed("evennia_rp_equipment"):
            unlock(owner, "weaving", {"timber": 6})
            cloak = craft(
                owner,
                "weaving",
                "wearable",
                crafting.CLOAK_NAME,
                crafting.CLOAK_DESC,
                {"worn_line": crafting.CLOAK_LINE, "slot": "cloak"},
                {"timber": 3},
                facets={"states": crafting.CLOAK_STATES},
            )
            items.append(cloak)
            # Verse Embroidery opens wearable + readable, closed to everyone else.
            items.append(
                craft(
                    owner,
                    "weaving",
                    "wearable",
                    crafting.SCARF_NAME,
                    crafting.SCARF_DESC,
                    {"worn_line": crafting.SCARF_LINE, "slot": "accessory"},
                    {"timber": 2},
                    verbs=[
                        {
                            "key": "readable",
                            "niche": "writing",
                            "configuration": {"text": crafting.SCARF_TEXT},
                        }
                    ],
                    pattern="verse-embroidery",
                )
            )
        grant(owner, "grain", 20, "staff", note="Sandbox Consumables")
        grant(owner, "ember", 20, "staff", note="Sandbox Broadcasts")
        from evennia_rp_crafting.models import Workshop
        from evennia_rp_crafting.services import active_unlocks

        for niche, kind, resource, name, beat in (
            (
                "cooking",
                "consumable",
                "grain",
                "a sample spice cake",
                "A warm scent of spice fills the air.",
            ),
            (
                "illusions",
                "broadcast",
                "ember",
                "a sample spark globe",
                "A spray of golden sparks blooms and fades.",
            ),
        ):
            count = active_unlocks(Workshop.objects.get(character=owner)).count()
            unlock(owner, niche, {resource: 3 * (count + 1)})
            items.append(
                craft(
                    owner,
                    niche,
                    kind,
                    name,
                    "A small demonstration craft.",
                    {"beats": [beat]},
                    {resource: 1},
                )
            )
        demo = authors[0]
        grant(demo, "timber", 100, "staff", note="Sandbox crafting inputs")
        if apps.is_installed("evennia_economy"):
            credit(demo, 1500, note="Sandbox crafting Workshop")
        unlock(demo, "music", {"timber": 3})
        unlock(demo, "decoration", {"timber": 6})
        lute = craft(
            demo,
            "music",
            "activatable",
            crafting.LUTE_NAME,
            crafting.LUTE_DESC,
            {"modes": {"play": [crafting.LUTE_MODE]}},
            {"timber": 3},
            facets={"senses": crafting.LUTE_SENSES},
        )
        lantern = craft(
            demo,
            "decoration",
            "installable",
            crafting.FIXTURE_NAME,
            crafting.FIXTURE_DESC,
            {
                "room_line": crafting.FIXTURE_LINE,
                "smell": crafting.FIXTURE_SMELL,
                "sound": crafting.FIXTURE_SOUND,
            },
            {"timber": 1},
        )
        items += [lute, lantern]
        unlock(demo, "companions", {"timber": 9})
        bird = craft(
            demo,
            "companions",
            "companion",
            crafting.COMPANION_NAME,
            crafting.COMPANION_DESC,
            {},
            {"timber": 2},
            verbs=[
                {
                    "key": "activatable",
                    "niche": "music",
                    "configuration": {"modes": {"bow": [crafting.COMPANION_TRICK]}},
                }
            ],
        )
        items.append(bird)
        if apps.is_installed("evennia_economy"):
            from evennia_rp_crafting.modifiers import accept, propose

            grant(demo, "ember", 20, "staff", note="Sandbox Modifier inputs")
            unlock(demo, "enchanting", {"ember": 12})
            service = propose(
                demo,
                demo,
                lute,
                "enchanting",
                "modifier_aura",
                {"line": "A faint silver shimmer follows the strings."},
                {"ember": 1},
            )
            accept(demo, service.pk)
        if apps.is_installed("evennia_rp_equipment"):
            from evennia_rp_crafting.letters import seal

            count = active_unlocks(Workshop.objects.get(character=demo)).count()
            unlock(demo, "jewellery", {"timber": 3 * (count + 1)})
            signet = craft(
                demo,
                "jewellery",
                "wearable",
                crafting.SIGNET_NAME,
                "A silver ring engraved with a rose.",
                {"worn_line": "a rose signet ring", "slot": "finger"},
                {"timber": 2},
                facets={"signet": {"design": crafting.SEAL_DESIGN}},
            )
            signet.move_to(owner, quiet=True)
            seal(owner, letter, signet)
            items.append(signet)
        for item in items:
            item.tags.add(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY)
            if item not in (lantern, bird):
                item.move_to(rooms["market"], quiet=True)
        from evennia_rp_crafting.fixtures import install

        original = demo.location
        had_builder = demo.permissions.check("Builder")
        demo.location = rooms["market"]
        demo.permissions.add("Builder")
        try:
            install(demo, lantern, rooms["market"])
            from evennia_rp_crafting.companions import set_mode

            set_mode(demo, bird, "stay")
        finally:
            demo.location = original
            if not had_builder:
                demo.permissions.remove("Builder")
        counts["crafted_items"] = len(items)
        return counts

    def _seed_patterns(self, owner):
        """Spreading demonstration Patterns; definitions are updated, never duplicated."""
        from django.utils import timezone

        from evennia_rp_crafting.models import Pattern, PatternKnowledge
        from world.sandbox import crafting

        for key, spec in crafting.PATTERNS.items():
            pattern, _ = Pattern.objects.update_or_create(
                key=key,
                defaults=spec | {"archived": False},
                create_defaults=spec | {"stage": "spreading", "stage_changed_at": timezone.now()},
            )
            PatternKnowledge.objects.get_or_create(
                pattern=pattern,
                character=owner,
                defaults={"character_name": owner.key, "learned_via": "staff"},
            )

    def _create_rp_playground(self, rooms, authors):
        """Catalog, finalized demo builds, a stat-block dummy and two challenges."""
        from django.apps import apps
        from evennia.utils.create import create_object

        room = rooms["proving"]
        dummy = create_object(
            "typeclasses.characters.Character",
            key=content.RP_DUMMY_NAME,
            location=room,
            tags=[(SANDBOX_TAG, SANDBOX_TAG_CATEGORY)],
            attributes=[
                ("desc", content.RP_DUMMY_DESC),
                ("rp_stat_block", content.RP_DUMMY_STAT_BLOCK, "sandbox"),
            ],
        )
        dummy.db.sandbox_slug = "rp-dummy"
        for author in authors:
            author.location = room
        counts = {"rp_stat_blocks": 1, "rp_builds": 0, "rp_challenges": 0}
        if apps.is_installed("evennia_rp_chargen"):
            from evennia_rp_chargen import abilities, services
            from evennia_rp_chargen.catalog import seed_catalog
            from evennia_rp_chargen.models import AbilityDefinition, TagDefinition
            from evennia_rp_rules.ruleset import get_ruleset

            seed_catalog(update=True)
            # Retain old copies and references for players, but retire these
            # entries from the public catalog if an earlier seed created them.
            for row in TagDefinition.objects.filter(key__in=content.RP_RETIRED_TAGS):
                row.archive()
            for row in AbilityDefinition.objects.filter(key__in=content.RP_RETIRED_ABILITIES):
                row.archive()
            for author, spec in zip(authors, content.RP_SAMPLE_BUILDS, strict=True):
                for stat in get_ruleset().stats:
                    services.set_stat(author, stat, "B")
                services.finalize(author)
                for stat, count in spec["edge"].items():
                    services.set_edge(author, stat, count)
                for stat, count in spec["weakness"].items():
                    services.set_weakness(author, stat, count)
                for ability, tag in spec["abilities"]:
                    abilities.grant(author, ability, tag)
                counts["rp_builds"] += 1
        if apps.is_installed("evennia_rp_contest"):
            from evennia_rp_contest.parsing import ChallengeRequest
            from evennia_rp_contest.services import open_challenge

            for spec in content.RP_CHALLENGES:
                open_challenge(authors[0], ChallengeRequest(**spec))
                counts["rp_challenges"] += 1
        if apps.is_installed("evennia_rp_equipment"):
            counts["rp_gear"] = self._create_rp_gear(room, authors)
        if apps.is_installed("evennia_rp_combat"):
            from evennia_rp_combat import services as combat
            from evennia_rp_combat import tactics

            combat.setup(authors[0], reason="Proving Grounds: consent-based practice")
            if apps.is_installed("evennia_rp_party"):
                from evennia_rp_party import rules as party_rules

                def seed_party(state):
                    return party_rules.prepare(state, "Practice Formation", "practice")

                combat.execute(
                    authors[0], "prepared an empty practice party; no PC enrolled", seed_party
                )
                counts["combat_parties"] = 1
                room.db.desc += (
                    "\n\nParty practice: after +combat/join practice, +party lists an empty "
                    "Practice Formation team you may join yourself. Choose Front/Back/Flex "
                    "with +party/formation; Back Cover requires explicit permission. "
                    "See help +party and the Party guide. For Boss Check practice, an "
                    "opposing controller explicitly joins Boss Mode with +combat/join "
                    "opposition=3,4, then uses +bosscheck Practice Formation=tank. "
                    "Inspect /preview before /resolve; targets may /withdraw individually "
                    "or /cancel their Party's Check. Nobody is enrolled automatically. "
                    "See help +bosscheck for raids, Special and Contest challenges."
                )
            for author in authors:
                tactics.save(author, "Balanced", appetite="balanced", rps_appetite="balanced")
            counts["combat_tactics"] = len(authors)
            if apps.is_installed("evennia_rp_chargen"):
                from evennia_rp_chargen import moves

                for author in authors:
                    move = moves.create(
                        author, "Ready Guard", power=1, accuracy=1, effects=["resist_stance"]
                    )
                    moves.equip(author, move.key)
                counts["combat_signatures"] = len(authors)
                from evennia_rp_chargen import abilities

                for author, keys in zip(authors, content.RP_SAMPLE_COMBAT_ABILITIES, strict=True):
                    for key in keys:
                        abilities.grant(author, key)
                counts["combat_abilities"] = len(authors)
            room.db.desc += (
                "\n\nCombat practice: +combat shows personal turns and your queue. "
                "+combat/join <side> explicitly accepts a fight; everyone may use "
                "+combatstory. Sample builds carry Ready Guard Signatures, Balanced Tactics "
                "and combat Abilities such as Flowing Guard and Bait. "
                "See help +combat and the Combat guide."
            )
        return counts

    def _create_rp_gear(self, room, authors):
        """Practice gear: some on the floor, some worn by the demonstration characters.

        Worn pieces go through the real wear service, so their requirements are
        checked against the builds seeded just above and the change guard holds
        those pips and abilities from the start.
        """
        from evennia.utils.create import create_object

        from evennia_rp_equipment import conf as gear_conf
        from evennia_rp_equipment import outfits
        from evennia_rp_equipment import services as gear
        from evennia_rp_equipment.requirements import parse

        for spec in content.RP_GEAR:
            wearer = None if spec["worn_by"] is None else authors[spec["worn_by"]]
            item = create_object(
                gear_conf.get("RP_EQUIPMENT_TYPECLASS"),
                key=spec["key"],
                location=wearer or room,
                home=room,
                tags=[(SANDBOX_TAG, SANDBOX_TAG_CATEGORY)],
                attributes=[("desc", spec["desc"])],
            )
            item.maker_name = content.RP_GEAR_MAKER
            item.slot = spec["slot"]
            item.worn_line = spec["line"]
            item.requirement_data = [parse(text).to_dict() for text in spec["requires"]]
            item.sealed = True  # the quartermaster's work; nobody edits it
            if wearer is not None:
                gear.wear(wearer, item)
        for author in authors:
            outfits.save(author, "Practice")
        return len(content.RP_GEAR)

    def _tag(self, obj):
        obj.tags.add(SANDBOX_TAG, category=SANDBOX_TAG_CATEGORY)

    def _tag_stable(self, obj):
        obj.tags.add(STABLE_TAG, category=SANDBOX_TAG_CATEGORY)

    # ------------------------------------------------------------------
    # Rooms
    # ------------------------------------------------------------------

    def _spawn_room(self):
        """Return the permanent room settings.START_LOCATION points at.

        This is the Arrival Hall, and the seeder re-dresses it rather than
        creating it. The reason is that START_LOCATION/DEFAULT_HOME must be
        dbrefs: Evennia resolves them with ObjectDB.objects.get_id(), which
        does not accept names. A hall created fresh each run would take a new
        dbref every time and leave those settings pointing at a deleted room,
        so every new character would spawn nowhere.

        Limbo (#2) is created once by `evennia migrate` and never deleted, so
        it is the only dbref stable across both a reseed and a golden-DB
        restore. It carries STABLE_TAG, not SANDBOX_TAG, so _purge() leaves it.
        """
        from django.conf import settings
        from evennia.objects.models import ObjectDB

        dbref = getattr(settings, "START_LOCATION", None)
        room = ObjectDB.objects.get_id(dbref) if dbref else None
        if room is None:
            raise CommandError(
                f"settings.START_LOCATION ({dbref!r}) resolves to no object. It must be "
                "the dbref of an existing room - normally '#2', Limbo."
            )
        return room

    def _stable_room(self, slug):
        """Find a STABLE_TAG room by slug, or create one if this is a first run.

        Found by tag rather than by name so that renaming the room - which a
        playtester can do the moment they take Builder - cannot orphan it and
        leave the next reseed building a duplicate beside it.
        """
        from evennia.utils import create
        from evennia.utils.search import search_tag

        tagged = [
            obj
            for obj in search_tag(STABLE_TAG, category=SANDBOX_TAG_CATEGORY)
            if obj.db.sandbox_slug == slug
        ]
        if tagged:
            return tagged[0]
        room = create.create_object("typeclasses.rooms.Room", key=slug)
        self._tag_stable(room)
        return room

    def _create_rooms(self):
        """Build both halves of the world, keyed by slug.

        Returns a dict of {slug: room}. Slugs rather than names because names
        are display text the user is expected to edit, and a rename must not
        silently repoint an exit table or a region membership.
        """
        from evennia.utils import create

        rooms = {}

        for spec in content.OOC_ROOMS:
            if spec.slug == content.ARRIVAL_SLUG:
                room = self._spawn_room()
                self._tag_stable(room)
            elif spec.slug in STABLE_ROOM_SLUGS:
                room = self._stable_room(spec.slug)
            else:
                room = create.create_object("typeclasses.rooms.Room", key=spec.name)
                self._tag(room)
            room.key = spec.name
            room.db.desc = spec.desc
            # The slug is what _stable_room() matches on across runs, and what
            # tests assert against. Stored on the room rather than inferred
            # from the key, which is the thing that changes.
            room.db.sandbox_slug = spec.slug
            # Reset rather than assume: a stable room survives every purge, so
            # anything a builder changed on it last session is still here.
            room.room_type = "ooc"
            room.set_terrain(None)
            rooms[spec.slug] = room

        for spec in content.IC_ROOMS:
            room = create.create_object("typeclasses.rooms.Room", key=spec.name)
            self._tag(room)
            room.db.desc = spec.desc
            room.db.sandbox_slug = spec.slug
            # "staff" is one of the two room types evennia_maps hardcodes as
            # never web-visible (permissions.py). Unlike "ooc" it is a privacy
            # rule, not cosmology: the room *is* placed on the grid, and the
            # tile is then withheld from every non-staff reader - which is why
            # a playtester can watch it appear by running +sandbox/builder on.
            room.room_type = "staff" if spec.slug == content.STAFF_ROOM_SLUG else "ic"
            # Read duck-typed by evennia_maps (views.tile_hangout_type) and by
            # evennia_social's +hangouts, off the same attribute. None for
            # every room content.py does not name.
            room.hangout_type = content.HANGOUTS.get(spec.slug)
            # MapsRoomMixin (typeclasses/rooms.py). set_terrain() rather than
            # assigning terrain_tags, so terrain_changed fires and any tile
            # already placed for this room refreshes its snapshot. Here the
            # tiles do not exist yet, so it is place_tile() that reads these
            # — the call still goes through the mixin so the seeded world
            # matches what a builder typing the same thing would produce.
            room.set_terrain(set(spec.terrain) or None)
            rooms[spec.slug] = room

        return rooms

    def _create_places(self, rooms):
        """Seed two empty Places in the Posing Studio when Posing is installed."""
        from django.apps import apps

        if not apps.is_installed("evennia_posing"):
            return 0

        from evennia_posing.models import Place

        room = rooms["posing"]
        count = 0
        for spec in content.POSING_PLACES:
            name = " ".join(spec["name"].split())
            Place.objects.update_or_create(
                room=room,
                name_key=name.casefold(),
                defaults={
                    "name": name,
                    "description": spec["description"],
                    "capacity": spec["capacity"],
                    "show_murmur": spec["show_murmur"],
                },
            )
            count += 1
        return count

    def _create_exits(self, rooms):
        """Wire the hub-and-spoke wing, the IC grid, and the one boundary.

        Only content.IC_LINKS carries direction aliases (all but the Garden's
        way back to the Plaza, left for the map to tag). evennia_maps' layout
        walks exits it can resolve to a canonical direction, matching the key
        *or* any alias — so "go archive" still works while the map still knows
        the Archive is north. Everything in the OOC wing, the boundary exit,
        and content.IC_FLAVOR_LINKS deliberately carry none, so none of them
        extend the grid.

        Exits are created before any tile exists, so the auto-placement
        listener (evennia_maps.listeners) no-ops throughout; _create_map()
        derives the whole grid in one pass instead.
        """
        count = 0

        # Hub to each spoke and back. Direction-less by construction: the keys
        # come from content.OOC_SPOKE_EXIT_KEYS and no alias is ever attached.
        hub = rooms[content.ARRIVAL_SLUG]
        for slug in content.OOC_SPOKE_SLUGS:
            out_key, back_key = content.OOC_SPOKE_EXIT_KEYS[slug]
            count += self._link(hub, rooms[slug], out_key, back_key)

        # The one door between the two halves.
        out_key, back_key = content.IC_BOUNDARY_EXIT_KEYS
        count += self._link(hub, rooms[content.IC_ENTRY_SLUG], out_key, back_key)

        # The IC grid: the only exits the map can walk.
        for a_slug, b_slug, (a_key, a_dir), (b_key, b_dir) in content.IC_LINKS:
            count += self._link(
                rooms[a_slug], rooms[b_slug], a_key, b_key, a_alias=a_dir, b_alias=b_dir
            )

        # An IC exit with no direction alias, so the map visibly does not grow
        # through it. Demonstrating the trap beats hiding it.
        for a_slug, b_slug, a_key, b_key in content.IC_FLAVOR_LINKS:
            count += self._link(rooms[a_slug], rooms[b_slug], a_key, b_key)

        return count

    def _link(self, a, b, a_key, b_key, *, a_alias=None, b_alias=None):
        """Create a bidirectional exit pair. Returns the number made (2)."""
        from evennia.utils import create

        for source, destination, key, alias in (
            (a, b, a_key, a_alias),
            (b, a, b_key, b_alias),
        ):
            exit_obj = create.create_object(
                "typeclasses.exits.Exit",
                key=key,
                aliases=[alias] if alias else None,
                location=source,
                destination=destination,
            )
            self._tag(exit_obj)
        return 2

    def _create_plaques(self, rooms):
        """One plaque per OOC room, naming that room's command family.

        The framing sentence is the user's (content.OocRoom.plaque); the list
        of commands under it is rendered from OocRoom.commands, which is
        documentation rather than prose. IC rooms get none — they are meant to
        read as setting, not as a tutorial.
        """
        from evennia.utils import create

        count = 0
        for spec in content.OOC_ROOMS:
            plaque = create.create_object(
                "typeclasses.objects.Object",
                key=content.PLAQUE_KEY,
                location=rooms[spec.slug],
            )
            lines = [spec.plaque]
            if spec.commands:
                lines += ["", "Commands demonstrated here:"]
                lines += [f"  {command}" for command in spec.commands]
            plaque.db.desc = "\n".join(lines)
            self._tag(plaque)
            count += 1
        return count

    # ------------------------------------------------------------------
    # Django-row content
    # ------------------------------------------------------------------

    def _seed_characters(self):
        """Create owned demo speakers without attributing fixtures to player characters."""
        from evennia.utils.create import create_object

        return [
            create_object(
                "typeclasses.characters.Character",
                key=name,
                tags=[(SANDBOX_TAG, SANDBOX_TAG_CATEGORY)],
                attributes=[
                    ("desc", "[Placeholder] A demonstration scene participant."),
                    (
                        "profile_role",
                        "[Placeholder] A storyteller."
                        if index == 0
                        else "[Placeholder] A visiting archivist.",
                    ),
                ],
            )
            for index, name in enumerate(content.SCENE_SPEAKERS)
        ]

    def _create_boards(self, authors):
        # Django-model content (boards/posts and the calendar/lore/plot rows
        # below) has no Evennia tag handler, so it's purged by name/title in
        # _purge() rather than by the sandbox_default tag.
        from evennia_boards.models import Board, Post
        from evennia_boards.services import create_board

        by_slug = {}
        board_types = {"general": Board.BoardType.OOC, "cutscenes": Board.BoardType.IC}
        for position, spec in enumerate(content.BOARDS, start=1):
            by_slug[spec["slug"]] = create_board(
                spec["name"],
                spec["description"],
                board_type=board_types.get(spec["slug"], Board.BoardType.OOC),
                position=position,
            )

        for index, post in enumerate(content.BOARD_POSTS):
            author = authors[index % len(authors)] if authors else None
            Post.create_post(
                board=by_slug[post["board_slug"]],
                author=author,
                title=post["title"],
                content=post["body"],
            )
        return len(by_slug)

    def _create_calendar_events(self, authors):
        """One open event and one public lottery event, both in the future.

        Both must be in the future or the map never shows them at all: the
        upcoming_events overlay filters on scheduled_time >= now. The
        second event carries is_staff_event, which selects lottery RSVP mode.
        Both events remain visible in the map overlay for every viewer.

        Returned as {slug: event} rather than counted, because _link_overlays()
        attaches each to a scene: that link is the only path an event has to a
        room, and so the only way either reaches the map at all.
        """
        from datetime import UTC, datetime, timedelta

        from evennia_calendar.models import CalendarEvent, EventTag
        from evennia_links.topics import topic_automation

        events = {}
        # Seeded, so nobody following a tag hears that a player posted it.
        with topic_automation(CalendarEvent):
            for offset, spec in enumerate(content.CALENDAR_EVENTS):
                event = CalendarEvent.create_event(
                    creator=authors[0] if spec["hosted"] and authors else None,
                    title=spec["title"],
                    # Staggered so the calendar page and the popup have a stable
                    # soonest-first order rather than a pk tiebreak.
                    scheduled_time=datetime.now(UTC) + timedelta(days=7 + offset),
                    description=spec["description"],
                    emphasis=CalendarEvent.Emphasis.FREEFORM,
                    is_staff_event=spec["is_staff_event"],
                )
                if spec["tag"]:
                    # Kept on a reseed: players may have put it on their own events.
                    event.tags.add(EventTag.objects.get_or_create(name=spec["tag"])[0])
                events[spec["slug"]] = event
        return events

    def _create_lore(self, authors):
        from evennia_lore.models import LoreEntry, LoreTag

        # Returned so _link_overlays() can attach these to the region — lore
        # hangs off regions, never off rooms, which is why the has_lore overlay
        # resolves each room's primary region before it can answer.
        tags = {
            spec["name"]: LoreTag.objects.get_or_create(
                name=spec["name"], defaults={"is_major": spec["is_major"]}
            )[0]
            for spec in content.LORE_TAGS
        }
        entries = {}
        for index, spec in enumerate(content.LORE_ENTRIES):
            author = authors[index % len(authors)] if authors else None
            entry = LoreEntry.create_entry(
                title=spec["title"],
                author=author,
                body=spec["body"],
                privacy=LoreEntry.Privacy.PUBLIC,
                kind=spec.get("kind"),
                accuracy=spec.get("accuracy"),
                ooc_notes=spec.get("ooc_notes", ""),
            )
            entry.tags.set([tags[name] for name in spec.get("tags", ())])
            if spec.get("sealed_notes"):
                entry.seal(spec["sealed_notes"])
            if spec.get("affirmed"):
                # Seeded, not decided by anyone: no notice to the author.
                entry.affirm(notify=False)
            entries[spec["slug"]] = entry
        return entries

    def _create_plot(self):
        from django.db.models import Max

        from evennia_plots.models import PlotArc, PlotThread

        # PlotArc has no create classmethod, so assign arc_number ourselves.
        # Compute max+1 (rather than hardcoding 1) and only claim is_current
        # when no other arc already holds it — otherwise seeding on a DB where
        # staff already ran +arc would hit the unique arc_number / partial
        # unique is_current constraints and crash.
        next_num = (PlotArc.objects.aggregate(m=Max("arc_number")).get("m") or 0) + 1
        has_current = PlotArc.objects.filter(is_current=True).exists()
        PlotArc.objects.create(
            arc_number=next_num,
            name=content.PLOT_ARC["name"],
            description=content.PLOT_ARC["description"],
            arc_type=PlotArc.ArcType.STORY,
            is_current=not has_current,
        )
        PlotThread.create_thread(
            name=content.PLOT_THREAD["name"],
            creator=None,
            description=content.PLOT_THREAD["description"],
        )
        return 1, 1

    def _create_plot_threads(self, authors):
        """Owners and threads: a steered plot, its requests, a carried loose end, a quiet plot.

        Runs after _link_overlays() has activated The Founding Storm, because a
        thread request needs a plot that can be linked to. Everything goes
        through evennia_plots.threads, the same rules +plot and the web use.
        """
        from datetime import timedelta

        from django.utils import timezone

        from evennia_plots import threads as svc
        from evennia_plots.models import PlotArc, PlotOwner, PlotTag, PlotThread, ThreadLink

        if len(authors) < 2:
            return 0, 0
        owner = authors[0]
        storm = PlotThread.objects.get(name=content.PLOT_THREAD["name"])
        # The storm is seeded without a creator; the seeder hands it to its
        # storyteller directly, as staff would.
        PlotOwner.objects.create(
            plot=storm, character=owner, character_name=owner.key, added_by_name="System"
        )
        svc.set_policy(storm, owner, content.PLOT_STORM_POLICY)

        # The prelude ends first, leaving its open thread as a loose end.
        prelude = PlotThread.create_thread(
            name=content.PLOT_PRELUDE["name"],
            creator=owner,
            description=content.PLOT_PRELUDE["description"],
        )
        prelude.activate()
        loose = svc.add_thread(prelude, owner, content.PLOT_PRELUDE["loose_end"])
        prelude.conclude(concluded_by=owner)
        loose.refresh_from_db()
        ThreadLink.objects.create(
            from_thread=storm,
            to_thread=prelude,
            link_type=ThreadLink.LinkType.SEQUEL,
            created_by=owner,
            created_by_name=owner.key,
            is_accepted=True,
        )
        svc.carry(loose, owner, storm)
        count = 2

        for spec in content.PLOT_STORM_THREADS:
            thread = svc.add_thread(storm, owner, spec["title"], spec["detail"])
            if spec.get("sealed_answer"):
                svc.seal(thread, owner, spec["sealed_answer"])
            if "lead" in spec:
                svc.toggle_lead(thread, authors[spec["lead"]])
            count += 1
        requester = authors[content.PLOT_STORM_REQUEST["by"]]
        svc.add_thread(storm, requester, content.PLOT_STORM_REQUEST["title"])

        # Last, so the plots above keep their numbers. Activating it counts as
        # activity, so its dates are set back afterwards.
        spec = content.PLOT_QUIET
        sleeper = PlotThread.create_thread(
            name=spec["name"], creator=owner, description=spec["description"]
        )
        sleeper.activate()
        tag, _ = PlotTag.objects.get_or_create(name=spec["tag"])
        sleeper.tags.add(tag)
        stopped = timezone.now() - timedelta(days=spec["days"])
        PlotThread.objects.filter(pk=sleeper.pk).update(
            arc=PlotArc.objects.get(name=content.PLOT_ARC["name"]),
            created_at=stopped,
            last_activity_at=stopped,
        )
        return 3, count + 1

    # ------------------------------------------------------------------
    # Regions and maps
    # ------------------------------------------------------------------

    def _create_regions(self, rooms):
        """Build the three regions and every IC room's membership in them.

        Mirrors what +region/add-room does, including the is_primary flag: at
        most one membership per room may carry it (the DB enforces that), and
        it is the single deterministic answer the map's primary_region overlay,
        the region page's room list and lore's has_lore overlay all read.

        Two arrangements here are deliberate rather than incidental:

        - **Market Row has two memberships**, primary in the Commons and plain
          on the Waterfront. The region pages list it twice; the tile label
          stays one answer.
        - **The Undercity is archived**, and the undercroft rooms' *flagged*
          primary membership is in it. RegionMembership.primary_for() would
          answer "the Undercity" for those rooms; the map's overlay
          deliberately diverges and skips archived regions, so their tiles
          label as the Waterfront instead. Archiving happens after the
          memberships are written - Region.create_region() has no archived
          argument, and archiving first would not change the result anyway.

        The OOC wing is absent from all three. An OOC room is not IC geography
        - no tile, no membership - so the primary_region overlay and the region
        pages stay honestly in-character. Same set the map treats as
        off-limits, for the same reason.

        Returns {slug: Region}.
        """
        from evennia_regions.models import Region, RegionMembership

        regions = {}
        for spec in content.REGIONS:
            regions[spec["slug"]] = Region.create_region(
                name=spec["name"],
                creator=None,
                description=spec["description"],
            )

        for spec in content.IC_ROOMS:
            primary_slug, secondary_slugs = content.IC_REGION_MEMBERSHIPS[spec.slug]
            for region_slug, is_primary in [(primary_slug, True)] + [
                (slug, False) for slug in secondary_slugs
            ]:
                RegionMembership.objects.create(
                    region=regions[region_slug],
                    room=rooms[spec.slug],
                    room_name=spec.name,
                    is_primary=is_primary,
                )

        for spec in content.REGIONS:
            if spec["archived"]:
                regions[spec["slug"]].archive()

        return regions

    def _create_map(self, rooms):
        """Build all three IC planes: two derived walks and a short list of defects.

        Two coordinate pairs are written by hand for the whole IC world, and
        both are origins. Everything else on the surface and in the undercroft
        is derived: layout.plan() walks the canonical-direction exits out from
        the plaza and returns the moves that are mutually safe to write, and
        placement.apply_plan() writes exactly that set. Seeding it this way
        rather than with literal (x, y) pairs means the seed exercises the same
        code path a builder's +map/reflow does, and a broken direction alias in
        content.IC_LINKS surfaces as a missing tile rather than as a silently
        wrong-but-placed grid.

        The undercroft comes along for free. A `down` exit is a *vertical*
        direction (direction.py), so the same walk crosses into the adjacent
        elevation of the same zstack at the same (x, y) - four rooms placed
        without a coordinate written for any of them. The plane rows are
        pre-created only so they carry the names content.py gives them:
        resolve_stacked_plane() would scaffold the -1 plane by itself, but
        would call it "overworld (-1)".

        The interior is a second, separate walk. Nothing reaches it by
        direction - the doors from Consulate Hall are a plain exit onto a
        separate coordinate space (any other plane, except a floor of the same
        stack), which is precisely what makes it a portal rather than a
        neighbour - so it needs an anchor of its own.

        Then three defects are applied, in this order for a reason each. See
        content.py's "Deliberate map defects" section for what each one is for.
        """
        from evennia_maps import layout, nesting, placement
        from evennia_maps.models import MapPlane, RoomTile

        planes = {}
        for name, zstack, elevation, description in content.IC_PLANES:
            planes[name] = MapPlane.objects.create(
                name=name,
                zstack=zstack,
                elevation=elevation,
                description=description,
            )

        # The surface, and the undercroft under it.
        origin = rooms[content.MAP_ORIGIN_SLUG]
        # Pinned: the origin anchors the derived grid, so a later +map/reflow
        # started from somewhere else must not move it.
        placement.place_tile(origin, planes[content.PLANE_NAME], 0, 0, pinned=True)
        placement.apply_plan(layout.plan(origin))

        # The interior, from its own anchor.
        interior_origin = rooms[content.INTERIOR_ORIGIN_SLUG]
        placement.place_tile(
            interior_origin, planes[content.INTERIOR_PLANE_NAME], 0, 0, pinned=True
        )
        placement.apply_plan(layout.plan(interior_origin))
        nesting.set_nesting(planes[content.INTERIOR_PLANE_NAME], rooms["consulate"])

        # Defect 1: rooms with no tile at all, though a direction exit reaches
        # them from a room that has one. Placed and then removed rather than
        # skipped, because the walk derives them whether or not we want it to -
        # and because a deleted tile is exactly what the state being
        # demonstrated (a room dug before the map existed) leaves behind.
        RoomTile.objects.filter(room__in=[rooms[slug] for slug in content.UNMAPPED_SLUGS]).delete()

        # Defect 2: tiles at coordinates the walk disagrees with, so
        # +map/reflow has a two-step blocked cascade to report. Deleted first,
        # then re-placed: these coordinates are a rotation of the derived ones,
        # so there is no free cell to start an in-place move from and every
        # ordering of move_tile() calls would hit the (plane, x, y) unique
        # constraint.
        misplaced = content.MISPLACED_TILES
        RoomTile.objects.filter(
            room__in=[rooms[slug] for slug, _x, _y, _pinned in misplaced]
        ).delete()
        for slug, x, y, pinned in misplaced:
            placement.place_tile(
                rooms[slug], planes[content.UNDERCROFT_PLANE_NAME], x, y, pinned=pinned
            )

        return RoomTile.objects.filter(plane__name__in=PLANE_NAMES).count()

    def _create_scratch_plane(self, rooms):
        """Give the Drafting Room a tile on a plane of its own.

        The room exists so a playtester can `@dig north=Somewhere` and watch
        the map grow, and that only works if the room they dig *from* is
        already mapped: evennia_maps' auto-placement listener bails when the
        source room has no tile (listeners.py), silently, with no error. An
        unmapped Drafting Room would make the whole demo a no-op.

        A separate plane rather than a corner of the overworld, so a
        playtester's experiments never collide with — or vandalise — the IC
        grid. get_or_create rather than create: this plane is not purged, so
        that the tiles they earn survive a content reset along with the rooms.

        The Drafting Room is typed "ooc" like the rest of the wing, so this is
        the one place the seeder places such a tile deliberately. That is
        allowed on purpose — MAPS_UNMAPPABLE_ROOM_TYPES guards the *listener*,
        not the explicit write path — and `+map/check` reports it, which is the
        honest outcome rather than a silent exception.
        """
        from evennia_maps import placement
        from evennia_maps.models import MapPlane, RoomTile

        plane, _ = MapPlane.all_objects.get_or_create(
            name=content.DRAFTING_PLANE_NAME,
            defaults={
                "zstack": "",
                "elevation": 0,
                "description": "Scratch plane: rooms playtesters build for themselves.",
            },
        )
        drafting = rooms["drafting"]
        # Pinned so that a playtester running +map/reflow from one of their own
        # rooms cannot drag the anchor out from under everything else they dug.
        placement.place_tile(drafting, plane, 0, 0, pinned=True)
        return RoomTile.objects.filter(plane=plane).count()

    # ------------------------------------------------------------------
    # Scenes and the overlay links
    # ------------------------------------------------------------------

    def _create_scenes(self, rooms, authors):
        """Scenes placed to light three different overlays on three different tiles.

        One is left open, in Consulate Hall: that is has_active_scene, and -
        once _link_overlays() attaches an event to it - upcoming_events too.
        The rest are closed, and are what the heatmap (recent_scene_count) and
        the popup's log links (recent_scenes) read.

        The closed ones are distributed unevenly on purpose. The heatmap radius
        is min(4 + 2n, 16), so a grid where every room has exactly one closed
        scene demonstrates only that the layer draws; three in the Archive
        against one in Market Row demonstrates that it means something.

        All PUBLIC, so they show for anonymous web visitors rather than for
        staff only. Returns {slug: Scene}.
        """
        from datetime import timedelta

        from django.apps import apps

        if not apps.is_installed("evennia_scenes"):
            return {}

        from django.utils import timezone

        from evennia_scenes.models import LogEntry, Scene

        made = {}
        for index, spec in enumerate(content.SCENES):
            started = timezone.now() - timedelta(days=index, minutes=30)
            room = rooms[spec["room_slug"]]
            scene = Scene.objects.create(
                title=spec["title"],
                description=spec["description"],
                room=room,
                room_name=room.key,
                privacy=Scene.Privacy.PUBLIC,
                status=Scene.Status.OPEN,
            )
            for log_index, log in enumerate(spec.get("logs", ())):
                author_index = log.get("author_index", 0)
                author = authors[author_index] if author_index < len(authors) else None
                entry = LogEntry.create_entry(
                    scene=scene,
                    author=author,
                    content=log["content"],
                    log_type=log.get("log_type", LogEntry.LogType.POSE),
                )
                LogEntry.objects.filter(pk=entry.pk).update(
                    created_at=started + timedelta(minutes=3 * log_index)
                )
            if spec["closed"]:
                # close() rather than status=CLOSED at creation: close() is
                # what stamps ended_at, and the heatmap window filters on
                # ended_at - a hand-set status would produce a closed scene the
                # map never counts.
                scene.close()
                participants = list(scene.participants.filter(is_active=True))
                if participants:
                    participants[-1].leave()
            else:
                # The room-side half of evennia_scenes' integration contract
                # (see typeclasses/rooms.py): consumers read the pk off the
                # room without importing the contrib.
                room.active_scene_id = scene.pk
            Scene.objects.filter(pk=scene.pk).update(
                created_at=started,
                started_at=started if spec.get("logs") else None,
                ended_at=started + timedelta(minutes=15) if spec["closed"] else None,
            )
            scene.participants.update(joined_at=started)
            scene.participants.filter(is_active=False).update(
                left_at=started + timedelta(minutes=15)
            )
            made[spec["slug"]] = scene
        return made

    def _seed_rp_sessions(self, rooms, authors):
        """Completed, findable RP sessions for the map's Recent activity layer.

        See content.RP_SESSIONS. Written directly rather than through the
        tracker, which only records live poses. Returns the session count.
        """
        from datetime import timedelta

        from django.apps import apps

        if not apps.is_installed("evennia_rptracker"):
            return 0

        from django.utils import timezone

        from evennia_rptracker.models import RPSession, RPSessionPartner

        now = timezone.now()
        made = 0
        for spec in content.RP_SESSIONS:
            room = rooms[spec["room_slug"]]
            owner = authors[spec["author_index"]]
            partner = authors[1 - spec["author_index"]]
            start = now - timedelta(hours=spec["start_hours_ago"])
            last_pose = start + timedelta(hours=spec["hours"])
            session = RPSession.objects.create(
                character=owner,
                character_name=owner.key,
                room=room,
                room_name=room.key,
                status=RPSession.Status.COMPLETED,
                pose_count=12 * spec["hours"],
                findable=True,
                xp_awarded=True,
                xp_week=content.RP_SESSION_XP_WEEK,
            )
            RPSessionPartner.objects.create(
                session=session,
                partner=partner,
                partner_name=partner.key,
                pose_count=12 * spec["hours"],
                findable=True,
            )
            if spec.get("flagged"):
                session.flag("[Placeholder] A sample flag for staff review.")
            # started_at is auto_now_add, so the times are set afterwards.
            RPSession.objects.filter(pk=session.pk).update(
                started_at=start,
                activated_at=start,
                last_activity_at=last_pose,
                ended_at=last_pose + timedelta(minutes=content.RP_SESSION_IDLE_MINUTES),
                flagged_at=last_pose if spec.get("flagged") else None,
            )
            made += 1
        return made

    def _link_overlays(self, regions, entries, events, scenes):
        """The cross-domain links the tile overlays are actually driven by.

        Lore goes to one region only (content.LORE_REGION_SLUG). Attaching it
        to all three would light every tile, and an overlay that is true
        everywhere is indistinguishable from one that is broken.
        """
        from evennia_calendar.models import SceneCalendarLink
        from evennia_lore.models import LoreRegionLink, LoreSceneLink, PlotLoreLink
        from evennia_plots.models import PlotCalendarLink, PlotThread, ScenePlotLink

        count = 0
        # Lore attaches to a region, not to a room: has_lore lights every room
        # whose primary region has at least one published public entry.
        lore_region = regions[content.LORE_REGION_SLUG]
        for entry in entries.values():
            LoreRegionLink.objects.create(entry=entry, region_id=lore_region.pk)
            count += 1

        for entry_slug, scene_slug in content.LORE_SCENE_LINKS:
            if scene_slug not in scenes:
                continue
            LoreSceneLink.objects.create(entry=entries[entry_slug], scene_id=scenes[scene_slug].pk)
            count += 1

        thread = PlotThread.objects.get(name=content.PLOT_THREAD["name"])
        thread.activate()
        for entry_slug in content.LORE_PLOT_LINKS:
            PlotLoreLink.objects.create(thread_id=thread.pk, entry=entries[entry_slug])
            count += 1
        for scene_slug in content.PLOT_SCENE_SLUGS:
            if scene_slug not in scenes:
                continue
            ScenePlotLink.create_link(scene=scenes[scene_slug], thread=thread)
            count += 1
        # An event reaches the map only through a scene - there is no
        # CalendarEvent -> Room field anywhere in the calendar.
        for spec in content.CALENDAR_EVENTS:
            if spec["scene_slug"] not in scenes:
                continue
            SceneCalendarLink.objects.create(
                event=events[spec["slug"]], scene_id=scenes[spec["scene_slug"]].pk
            )
            count += 1
        for spec in content.CALENDAR_EVENTS:
            if spec["plot"]:
                plot = PlotThread.objects.get(name=spec["plot"])
                PlotCalendarLink.create_link(plot, events[spec["slug"]])
                count += 1
        return count

    def _create_private_preview(self, authors):
        """Seed an off-grid stacked preview; anchor deletion purges its planes."""
        from evennia.utils.create import create_object

        from evennia_maps import placement

        rooms = []
        for name in content.PRIVATE_PREVIEW_ROOMS:
            room = create_object("typeclasses.rooms.Room", key=name)
            self._tag(room)
            room.tags.add("private_preview", category="sandbox")
            room.room_type = "ooc"
            room.allow_teleport = "secret"
            room.db.desc = content.PRIVATE_PREVIEW_DESC
            room.locks.add(f"control:id({authors[0].pk})")
            rooms.append(room)
        plane = placement.create_private_stack(
            rooms[0], content.PRIVATE_PREVIEW_PLANES[0], actor=authors[0]
        )
        floor = placement.resolve_stacked_plane(plane, 1)
        floor.name = content.PRIVATE_PREVIEW_PLANES[1]
        floor.save(update_fields=["name"])
        placement.place_tile(rooms[1], floor, 0, 0)
        for key, source, target in (("up", rooms[0], rooms[1]), ("down", rooms[1], rooms[0])):
            self._tag(
                create_object(
                    "typeclasses.exits.Exit", key=key, location=source, destination=target
                )
            )
        return len(rooms)

    def _create_moderation_demo(self):
        """A private sample application; preserve staff decisions on reseeding."""
        import secrets

        from evennia.accounts.accounts import DefaultGuest
        from evennia.accounts.models import AccountDB
        from evennia.utils.create import create_account, create_object

        from evennia_moderation.admissions import submit_application
        from evennia_moderation.models import Application, Referral

        name = "SampleApplicant"
        if (
            Application.objects.filter(account_name=name).exists()
            or Referral.objects.filter(account_name=name).exists()
            or AccountDB.objects.filter(username__iexact=name).exists()
        ):
            return
        guest = create_account(
            "AdmissionDemoGuest",
            "",
            secrets.token_urlsafe(32),
            typeclass=DefaultGuest,
            permissions=["Guests"],
        )
        character = create_object(
            "evennia.objects.objects.DefaultCharacter", key="Sample guest applicant"
        )
        character.account = guest
        guest.characters.add(character)
        character.tags.add("character", category="guest")
        try:
            submit_application(
                guest=character,
                username=name,
                password=secrets.token_urlsafe(32),
                answers={
                    "introduction": "A demonstration application for staff to review.",
                    "conduct": True,
                },
                address="192.0.2.10",
            )
        finally:
            character.delete()
            guest.delete()

    def _archive_channel_logs(self):
        """One-time cutover; run seed_sandbox with the server stopped.

        Channel history and the website read the active filename. Keep old
        account-named logs in a private archive and give each channel a fresh
        filename, so renaming Guest cannot resurrect an earlier Welcome log.
        """
        from glob import escape
        from pathlib import Path
        from uuid import uuid4

        from django.conf import settings
        from evennia.comms.models import ChannelDB

        if settings.EVENNIA_COMMS_IDENTITY != "character":
            return
        log_dir = Path(settings.LOG_DIR).resolve()
        for channel in ChannelDB.objects.all():
            if getattr(channel, "is_ic", False) or channel.db.comms_log_version == "character":
                continue
            filename = channel.get_log_filename()
            if filename:
                path = (log_dir / filename).resolve()
                if not path.is_relative_to(log_dir):
                    raise CommandError("Channel logs must be inside LOG_DIR before cutover.")
                files = [path, *path.parent.glob(escape(path.name) + ".*")]
                archive = log_dir / "account-history-archive" / uuid4().hex
                for old in files:
                    if old.is_file():
                        archive.mkdir(parents=True, exist_ok=True)
                        old.rename(archive / old.name)
                channel.set_log_filename(f"channel_{channel.pk}_{uuid4().hex}.log")
                channel._log_file = None  # Evennia 6 setter leaves its read cache intact.
            channel.db.comms_log_version = "character"

    def _create_guest_wing(self):
        from evennia.utils.create import create_channel, create_object
        from evennia.utils.search import search_tag

        rooms = {}
        for slug, name, description in content.GUEST_ROOMS:
            found = list(search_tag(slug, category="guest_seed"))
            if len(found) > 1:
                raise ValueError("Duplicate guest wing identity")
            room = found[0] if found else create_object("typeclasses.rooms.Room", key=name)
            if not found:
                room.db.desc = description
            room.tags.add(slug, category="guest_seed")
            room.tags.add(STABLE_TAG, category=SANDBOX_TAG_CATEGORY)
            room.tags.add("wing", category="guest")
            room.room_type = "ooc"
            if slug == "lounge":
                room.tags.add("start", category="guest")
            rooms[slug] = room
        from evennia.objects.models import ObjectDB

        for source, destination, key in (
            ("lounge", "practice", "practice"),
            ("practice", "lounge", "lounge"),
        ):
            if not ObjectDB.objects.filter(
                db_location=rooms[source], db_destination=rooms[destination]
            ).exists():
                create_object(
                    "typeclasses.exits.Exit",
                    key=key,
                    location=rooms[source],
                    destination=rooms[destination],
                )
        from evennia.comms.models import ChannelDB

        channels = list(ChannelDB.objects.get_by_tag("welcome", category="comms"))
        if not channels:
            # Re-tag an existing seed; communication policy uses only the new tag.
            channels = list(ChannelDB.objects.get_by_tag("chat", category="guest"))
        if not channels:
            if ChannelDB.objects.filter(db_key__iexact="Welcome").exists():
                raise CommandError("An unrelated channel already uses the Welcome name.")
            channel = create_channel(
                "Welcome",
                desc=content.WELCOME_CHANNEL_DESC,
                locks="listen:all();send:all();control:perm(Builder)",
            )
            channels = [channel]
        if len(channels) != 1:
            raise CommandError("Exactly one Welcome channel is required.")
        channel = channels[0]
        if ChannelDB.objects.filter(db_key__iexact="Welcome").exclude(pk=channel.pk).exists():
            raise CommandError("An unrelated channel already uses the Welcome name.")
        aliases = {}
        if channel.key != "Welcome":
            # Rewrite subscriber nicks while preserving personal aliases and
            # subscriptions. Stock nick replacements contain the old key.
            for subscriber in channel.subscriptions.all():
                aliases[subscriber] = [
                    nick[2]
                    for nick in subscriber.nicks.get(
                        category="channel", return_tuple=True, return_list=True
                    )
                    if nick[3].lower() == channel.key.lower()
                ]
                channel.post_leave_channel(subscriber)
        channel.key = "Welcome"
        channel.db.desc = content.WELCOME_CHANNEL_DESC
        for channel in channels:
            channel.tags.remove("chat", category="guest")
            channel.tags.add("welcome", category="comms")
        for subscriber, personal in aliases.items():
            channel.post_join_channel(subscriber)
            for alias in personal:
                channel.add_user_channel_alias(subscriber, alias)
