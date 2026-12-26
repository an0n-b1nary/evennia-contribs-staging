"""+readmode against the real senders: what waits, what doesn't, and in what order."""

import ast
import re
from pathlib import Path
from unittest import skipUnless

import evennia
from django.apps import apps
from django.test import SimpleTestCase, override_settings
from evennia.server.serversession import ServerSession
from evennia.utils.ansi import strip_ansi
from evennia.utils.create import create_account, create_object
from evennia.utils.test_resources import EvenniaTest
from typeclasses.characters import Character
from typeclasses.rooms import Room

import evennia_links
from evennia_rp_crafting.test_events import EventFixture
from world.sandbox.test_rp_partners import RPSeedMixin

HAS_READ_MODE = apps.is_installed("evennia_accessibility")
CONTRIBS = Path(evennia_links.__file__).resolve().parents[2]
MARKER = "(reading at own pace)"


def partners(*labels):
    missing = [label for label in labels if not apps.is_installed(label)]
    return skipUnless(HAS_READ_MODE and not missing, f"Partners absent: {missing}")


class ReadModeMixin:
    """The account plays char1 and reads; account2 plays char2 and acts."""

    character_typeclass = Character
    room_typeclass = Room

    def setUp(self):
        super().setUp()
        self.extras = []
        self.account.characters.add(self.char1)
        self.account.puppet_object(self.session, self.char1)
        self.peer = self.connect(self.account2, self.char2)
        self.read(self.account)
        self.sent()

    def tearDown(self):
        for session in self.extras:
            session.account.unpuppet_object(session)
            del evennia.SESSION_HANDLER[session.sessid]
        super().tearDown()

    def connect(self, account, character):
        sessid = 2 + len(self.extras)
        portal_side = ServerSession()
        portal_side.init_session("telnet", ("localhost", "testmode"), evennia.SESSION_HANDLER)
        portal_side.sessid = sessid
        evennia.SESSION_HANDLER.portal_connect(portal_side.get_sync_data())
        session = evennia.SESSION_HANDLER.session_from_sessid(sessid)
        self.extras.append(session)
        evennia.SESSION_HANDLER.login(session, account, testmode=True)
        self.play(session, account, character)
        return session

    def play(self, session, account, character):
        account.characters.add(character)
        character.locks.add(f"puppet:pid({account.pk})")
        account.puppet_object(session, character)
        self.assertEqual(session.puppet, character)

    def read(self, account, *, names=False):
        account.options.set("read_mode", "True")
        account.options.set("read_names_live", str(names))

    def run_as(self, session, line):
        session.puppet.execute_cmd(line, session=session)

    def payloads(self, session=None):
        """What one session was sent since the last clear."""
        session = session or self.session
        return [
            call.kwargs
            for call in evennia.SESSION_HANDLER.data_out.call_args_list
            if call.args and call.args[0] is session and "text" in call.kwargs
        ]

    def sent(self, session=None):
        """The same as plain text, clearing every session's record."""
        texts = [payload["text"] for payload in self.payloads(session)]
        evennia.SESSION_HANDLER.data_out.reset_mock()
        return "\n".join(
            strip_ansi(str(text[0] if isinstance(text, tuple) else text)) for text in texts
        )


@skipUnless(HAS_READ_MODE, "Accessibility absent")
class TestReadingRoomLines(ReadModeMixin, EvenniaTest):
    def test_a_pose_is_replayed_exactly_as_it_would_have_been_sent(self):
        self.account.options.set("read_mode", "False")
        self.run_as(self.peer, "pose bows to Char.")
        live = self.payloads()
        self.assertEqual(len(live), 1)
        self.assertIn("---", self.sent())  # The pose header is part of the line.

        self.read(self.account)
        self.run_as(self.peer, "pose bows to Char.")
        self.assertEqual(self.sent(), "")
        self.run_as(self.session, "+next")
        self.assertEqual(self.payloads()[0], live[0])
        self.assertIn("You're caught up.", self.sent())

    @partners("evennia_social")
    def test_an_ignored_pose_waits_in_its_place_as_the_placeholder(self):
        from evennia_social import ignore

        self.run_as(self.peer, "pose waves first.")
        ignore.set_entry(self.account, self.char2)
        self.run_as(self.peer, "pose waves second.")
        ignore.remove_entry(self.account, self.char2)
        self.run_as(self.peer, "pose waves third.")
        self.assertEqual(self.sent(), "")
        self.run_as(self.session, "+catchup")
        text = self.sent()
        self.assertNotIn("second", text)
        self.assertLess(text.index("waves first"), text.index("ignored"))
        self.assertLess(text.index("ignored"), text.index("waves third"))

    def test_table_talk_waits_once_for_a_reader_with_two_sessions(self):
        from evennia_posing.places import create_place, join_place, table_talk

        other = self.connect(self.account, self.char1)
        place = create_place(self.char1, self.room1, "Corner Table")
        for character in (self.char1, self.char2):
            join_place(character, self.room1, place.name)
        self.sent()
        table_talk(self.char2, "A quiet aside.", session=self.peer)
        self.assertEqual(self.payloads() + self.payloads(other), [])
        self.assertEqual(self.char1.unread_count(), 1)
        self.run_as(self.session, "+next")
        self.assertIn("A quiet aside.", str(self.payloads(other)))
        self.assertIn("A quiet aside.", self.sent())

    def test_movement_waits_and_is_labelled_from_another_room(self):
        self.char2.move_to(self.room2, move_type="traverse")
        self.assertEqual(self.sent(), "")
        self.char1.move_to(self.room2, move_type="teleport")
        self.assertIn(self.room2.key, self.sent())  # Your own arrival is live.
        self.run_as(self.session, "+next")
        text = self.sent()
        self.assertIn(f"[From {self.room1.key}]", text)
        self.assertIn(self.char2.key, text)

    def test_follow_finds_this_games_characters(self):
        # The typeclass here subclasses DefaultCharacter.
        self.run_as(self.session, f"+readmode/follow {self.char2.key}")
        self.assertIn("arrive at once", self.sent())
        self.run_as(self.peer, "pose waves.")
        self.assertIn("waves.", self.sent())
        self.run_as(self.session, f"+readmode/unfollow {self.char2.key}")
        self.sent()
        self.run_as(self.peer, "pose waves.")
        self.assertEqual(self.sent(), "")

    def test_ooc_stays_live(self):
        self.run_as(self.peer, "ooc Back in five.")
        self.assertIn("Back in five.", self.sent())

    def test_look_shows_one_marker_beside_the_reader(self):
        self.run_as(self.peer, "look")
        text = self.sent(self.peer)
        self.assertEqual(text.count(MARKER), 1)
        self.assertIn(f"{self.char1.key} {MARKER}", text)

    @partners("evennia_scenes")
    def test_catchup_links_only_scenes_the_reader_can_open(self):
        from evennia_scenes.models import Scene

        # Developers and superusers can open every scene.
        self.account.permissions.clear()
        self.account.is_superuser = False
        self.account.save()
        self.char1.permissions.clear()
        scene = Scene.objects.create(title="Rooftop", room=self.room1, creator=self.char2)
        self.room1.active_scene_id = scene.pk
        for privacy, linked in (("public", True), ("private", False)):
            with self.subTest(privacy=privacy):
                Scene.objects.filter(pk=scene.pk).update(privacy=privacy)
                self.room1.msg_contents(("Someone waves.", {"type": "pose"}), from_obj=self.char2)
                self.assertEqual(self.sent(), "")
                self.run_as(self.session, "+catchup")
                text = self.sent()
                self.assertIn("Someone waves.", text)
                self.assertEqual(f"/scenes/{scene.pk}/" in text, linked)

    @partners("evennia_scenes")
    def test_catchup_links_follow_the_websites_staff_policy(self):
        from evennia_scenes.models import Scene

        self.account.permissions.clear()
        self.account.is_superuser = False
        self.account.save()
        self.char1.permissions.clear()
        scene = Scene.objects.create(
            title="Rooftop", room=self.room1, creator=self.char2, privacy="private"
        )
        self.room1.active_scene_id = scene.pk
        self.client.force_login(self.account)
        for in_game, web in (("all", "false"), ("false", "all")):
            with (
                self.subTest(in_game=in_game, web=web),
                override_settings(
                    SCENES_STAFF_LOCK=f"cmd:{in_game}()", EVENNIA_WEB_STAFF_LOCK=f"cmd:{web}()"
                ),
            ):
                self.room1.msg_contents(("Someone waves.", {"type": "pose"}), from_obj=self.char2)
                self.run_as(self.session, "+catchup")
                linked = f"/scenes/{scene.pk}/" in self.sent()
                self.assertEqual(linked, web == "all")
                opened = self.client.get(f"/scenes/{scene.pk}/").status_code == 200
                self.assertEqual(linked, opened)


@partners("evennia_npcs")
@override_settings(NPCS_ALLOW_FULL_PUPPET=True)
class TestReadingNPCs(ReadModeMixin, EvenniaTest):
    def test_a_portrayed_npc_waits_for_others_and_is_live_for_its_player(self):
        from evennia_npcs import services as npcs

        self.read(self.account2)
        npcs.control(
            self.char2, npcs.spawn(self.char2, npcs.create_blueprint(self.char2, "Porter"))
        )
        self.sent()
        self.run_as(self.peer, "pose bows.")
        self.assertEqual(self.payloads(), [])
        self.assertIn("Porter", self.sent(self.peer))
        self.run_as(self.session, "+next")
        self.assertIn("Porter", self.sent())

    @partners("evennia_rp_contest")
    def test_a_voided_npc_attempt_is_live_for_its_player(self):
        from evennia_npcs import services as npcs
        from evennia_rp_contest import services as contest
        from evennia_rp_contest.models import CheckRecord
        from evennia_rp_contest.parsing import parse_challenge
        from evennia_rp_rules.ruleset import get_ruleset

        ratings = {stat: "B" for stat in get_ruleset().stats}
        blueprint = npcs.create_blueprint(self.char1, "Porter", "template", stat_block=ratings)
        npcs.control(self.char1, npcs.spawn(self.char1, blueprint))
        challenge = contest.open_challenge(self.char2, parse_challenge("B=Climb"))
        self.run_as(self.session, f"+test #{challenge.number}={next(iter(ratings))}")
        self.char1.read_queued()
        self.sent()
        attempt = CheckRecord.objects.get().pk
        self.run_as(self.peer, f"+challenge/void #{challenge.number}.{attempt}")
        self.assertIn("voids attempt", self.sent())
        self.assertEqual(self.char1.unread_count(), 0)

    def test_a_full_puppet_keeps_its_own_queue(self):
        from evennia_npcs import services as npcs

        blueprint = npcs.create_blueprint(self.char1, "Full visitor", "unique")
        spawn = npcs.spawn(self.char1, blueprint)
        self.run_as(self.peer, "pose waves before.")
        npc = npcs.full_puppet(self.char1, spawn, self.session)
        self.sent()
        self.run_as(self.peer, "pose waves during.")
        self.assertEqual(self.sent(), "")
        self.assertEqual((npc.unread_count(), npc.reading_marker), (1, MARKER))
        self.run_as(self.session, "+catchup")
        text = self.sent()
        self.assertIn("waves during", text)
        self.assertNotIn("waves before", text)
        with self.captureOnCommitCallbacks(execute=True):
            npcs.return_from_full(npc, self.session)
        self.assertIn("You have 1 unread line.", self.sent())
        self.run_as(self.session, "+catchup")
        self.assertIn("waves before", self.sent())


@partners("evennia_rp_contest", "evennia_rp_chargen")
class TestReadingContests(ReadModeMixin, EvenniaTest):
    def test_an_opposed_result_waits_only_for_bystanders(self):
        from evennia_accessibility.models import QueuedLine, ReadingFollow
        from evennia_rp_chargen import services as chargen
        from evennia_rp_contest.models import OpposedInvitation
        from evennia_rp_rules.ruleset import get_ruleset

        for character in (self.char1, self.char2):
            for stat in get_ruleset().stats:
                chargen.set_stat(character, stat, "B")
            chargen.finalize(character)
        third = create_account("Watcher", None, "testpassword123")
        watcher = create_object(Character, key="Watcher", location=self.room1)
        bystander = self.connect(third, watcher)
        fan = create_account("Fan", None, "testpassword123")
        follower = create_object(Character, key="Fan", location=self.room1)
        self.connect(fan, follower)
        for account in (self.account2, third, fan):
            self.read(account)
        # Only the one who answers, not the one who asked.
        ReadingFollow.objects.create(account=fan, character=follower, target=self.char2)
        self.sent()
        with self.captureOnCommitCallbacks(execute=True):
            self.run_as(self.session, f"+contest {self.char2.key}=presence")
        invitation = OpposedInvitation.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.run_as(self.peer, f"+contest/answer #{invitation.pk}=presence")
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, OpposedInvitation.Status.RESOLVED)
        self.assertEqual(self.payloads(bystander), [])
        [line] = [line.text for line in QueuedLine.objects.all()]
        self.assertEqual((watcher.unread_count(), follower.unread_count()), (1, 0))
        self.assertIn(line, str(self.payloads(self.peer)))
        self.assertIn(line, str(self.payloads()))


@partners("evennia_accessibility", "evennia_rp_crafting")
class TestReadingCraftedEffects(ReadModeMixin, EventFixture, EvenniaTest):
    def test_a_crafted_effect_waits(self):
        from evennia_rp_crafting.events import use

        self.read(self.account2)
        item = self.item(beats=["First light."])
        self.sent()
        with self.captureOnCommitCallbacks(execute=True):
            use(self.char1, item)
        self.assertEqual(self.sent(self.peer), "")
        self.run_as(self.peer, "+next")
        self.assertIn("First light.", self.sent(self.peer))


@partners("evennia_rp_combat")
class TestReadingCombat(RPSeedMixin, ReadModeMixin, EvenniaTest):
    """Two seeded fighters and char1 watching, all reading with names off."""

    def setUp(self):
        super().setUp()
        self.first, self.second = self.samples
        self.account2.unpuppet_object(self.peer)
        self.play(self.peer, self.account2, self.first)
        rival = create_account("Rival", None, "testpassword123")
        self.rival = self.connect(rival, self.second)
        for account in (self.account2, rival):
            self.read(account)
        self.char1.move_to(self.grounds, quiet=True)
        self.sent()

    def waiting(self):
        return [who.unread_count() for who in (self.first, self.second, self.char1)]

    def test_an_attack_is_live_for_both_fighters_and_waits_for_a_bystander(self):
        from evennia_rp_combat import services

        with self.captureOnCommitCallbacks(execute=True):
            services.setup(self.first)
            services.join(self.first, "one")
            services.join(self.second, "two")
        for character in (self.first, self.second, self.char1):
            character.read_queued()
        with self.captureOnCommitCallbacks(execute=True):
            exchange = services.declare(self.first, [self.second])
        self.assertEqual(self.waiting()[:2], [0, 0])
        declared = self.waiting()[2]
        self.assertGreater(declared, 0)
        with self.captureOnCommitCallbacks(execute=True):
            services.react(self.second, f"{exchange}:1", "resist")
        self.assertEqual(self.waiting()[:2], [0, 0])
        self.assertGreater(self.waiting()[2], declared)
        self.assertEqual(services.render(self.first).count(MARKER), 2)

    def test_following_a_defender_makes_their_reaction_and_its_result_live(self):
        from evennia_accessibility.models import ReadingFollow
        from evennia_rp_combat import services

        with self.captureOnCommitCallbacks(execute=True):
            services.setup(self.first)
            services.join(self.first, "one")
            services.join(self.second, "two")
        ReadingFollow.objects.create(account=self.account, character=self.char1, target=self.second)
        self.char1.read_queued()
        with self.captureOnCommitCallbacks(execute=True):
            exchange = services.declare(self.first, [self.second])
        # Being attacked isn't something the defender does.
        declared = self.char1.unread_count()
        self.assertGreater(declared, 0)
        self.sent()
        with self.captureOnCommitCallbacks(execute=True):
            services.react(self.second, f"{exchange}:1", "resist")
        self.assertEqual(self.char1.unread_count(), declared)
        self.assertIn(f"{exchange} resolved", self.sent())

    @partners("evennia_rp_party")
    def test_a_passed_boss_check_is_live_for_the_party_it_tested(self):
        from evennia_rp_combat import services
        from evennia_rp_party import boss_services
        from evennia_rp_party import services as party

        with self.captureOnCommitCallbacks(execute=True):
            services.setup(self.first)
            services.join(self.first, "one", boss=3)
            services.join(self.second, "two")
            key = party.change(self.second, "create", "Heroes")
        self.second.read_queued()
        with self.captureOnCommitCallbacks(execute=True):
            [ident] = boss_services.issue(self.first, [key], "support", options={"value": "0"})
        view = boss_services.preview(self.first, ident)
        self.sent()
        with self.captureOnCommitCallbacks(execute=True):
            result = boss_services.resolve(
                self.first, ident, view["token"], acknowledgment="Table ready"
            )
        self.assertTrue(result["passed"])
        self.assertEqual(self.second.unread_count(), 0)
        self.assertIn(f"Check {ident}: passed", self.sent(self.rival))


# Every place a contrib sends the room a line, and whether +readmode holds it.
# A new sender fails the test below until someone decides which it is.
QUEUED, LIVE = "queued", "live"
ROOM_SENDERS = {
    ("evennia_economy/exchange.py", "_announce"): LIVE,
    ("evennia_npcs/commands.py", "PortrayalMixin.func"): QUEUED,
    ("evennia_npcs/commands.py", "BaseEmit.func"): QUEUED,
    ("evennia_npcs/commands.py", "BaseSemipose.func"): QUEUED,
    ("evennia_npcs/services.py", "portray"): QUEUED,
    ("evennia_posing/commands.py", "CmdEmit.func"): QUEUED,
    ("evennia_posing/commands.py", "CmdSemipose.func"): QUEUED,
    ("evennia_rp_chargen/locks.py", "_announce"): LIVE,
    ("evennia_rp_combat/services.py", "emit"): QUEUED,
    ("evennia_rp_contest/narration.py", "emit"): QUEUED,
    ("evennia_rp_crafting/companions.py", "pose"): QUEUED,
    ("evennia_rp_equipment/outfits.py", "apply"): LIVE,
    ("evennia_rp_equipment/services.py", "_announce"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._open"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._close"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._resume"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._title"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._privacy"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._join"): LIVE,
    ("evennia_scenes/commands.py", "CmdScene._leave"): LIVE,
    ("evennia_social/commands/mood.py", "CmdMood.func"): LIVE,
    ("evennia_social/commands/ooc.py", "CmdOoc.func"): LIVE,
}
# These message each recipient themselves instead of using msg_contents.
DIRECT_SENDERS = {
    "evennia_posing/places.py": '"type": "say"',
    "evennia_rp_crafting/emissions.py": '"type": "crafting_event"',
}


def agrees(call, sender):
    """True if one call's own source fits its entry in ROOM_SENDERS.

    A held line must have a type; the seam decides for marked ones. A live line
    must have none, or one read mode never holds.
    """
    from evennia_accessibility.typeclasses import QUEUED_KINDS

    typed = re.search(r"""["']type["']:|MESSAGE_TYPE""", call)
    if sender is QUEUED or not typed:
        return bool(typed) == (sender is QUEUED)
    kind = re.search(r"""["']type["']:\s*["'](\w+)["']""", call)
    return bool(kind) and kind[1] not in QUEUED_KINDS


def package_files(name):
    [package] = CONTRIBS.glob(f"*/{name}")
    for path in sorted(package.rglob("*.py")):
        if not path.name.startswith("test") and "tests" not in path.parts:
            yield path


def imported_modules(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


@skipUnless(HAS_READ_MODE, "Accessibility absent")
class TestReadModeBoundaries(SimpleTestCase):
    def test_every_room_sender_is_classified(self):
        found = {}

        def visit(node, path, scope):
            for child in ast.iter_child_nodes(node):
                inner = scope
                if isinstance(child, (ast.ClassDef, ast.FunctionDef)):
                    inner = (*scope, child.name)
                elif (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "msg_contents"
                ):
                    name = f"{path.relative_to(package.parent)}", ".".join(scope)
                    call = ast.get_source_segment(source, child)
                    found.setdefault(name, []).append(call)
                visit(child, path, inner)

        for package in sorted(CONTRIBS.glob("*/evennia_*")):
            for path in package_files(package.name):
                source = path.read_text(encoding="utf-8")
                visit(ast.parse(source), path, ())
        self.assertEqual(sorted(found), sorted(ROOM_SENDERS))
        for name, sender in ROOM_SENDERS.items():
            for call in found[name]:
                with self.subTest(name, call=call):
                    self.assertTrue(agrees(call, sender))

    def test_a_senders_own_call_decides(self):
        for call, queued, live in (
            ('room.msg_contents((text, {"type": "pose"}))', True, False),
            ("room.msg_contents((text, MESSAGE_TYPE.copy()))", True, False),
            ('room.msg_contents((text, {"type": kind}))', True, False),
            ('room.msg_contents((text, {"type": "ooc"}))', True, True),
            ("room.msg_contents(text)", False, True),
        ):
            with self.subTest(call):
                self.assertEqual((agrees(call, QUEUED), agrees(call, LIVE)), (queued, live))

    def test_direct_senders_still_type_their_lines(self):
        for name, kind in DIRECT_SENDERS.items():
            with self.subTest(name):
                [path] = CONTRIBS.glob(f"*/{name}")
                self.assertIn(kind, path.read_text(encoding="utf-8"))

    def test_senders_and_read_mode_meet_only_at_the_links_seam(self):
        senders = {name.split("/")[0] for name, _ in ROOM_SENDERS} | {"evennia_rp_party"}
        for sender in sorted(senders):
            for path in package_files(sender):
                with self.subTest(path=path):
                    self.assertFalse(
                        {
                            "evennia_accessibility.typeclasses",
                            "evennia_accessibility.models",
                        }
                        & set(imported_modules(path))
                    )
        for path in package_files("evennia_accessibility"):
            with self.subTest(path=path):
                roots = {module.split(".")[0] for module in imported_modules(path)}
                self.assertFalse(roots & (senders - {"evennia_scenes"}))
