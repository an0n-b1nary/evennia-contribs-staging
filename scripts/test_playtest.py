"""Protocol, fault handling and ownership tests without a live game database."""

import errno
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, call, patch

import playtest
from playtesting.client import Client, ClientError, Decoder, SocketTransport
from playtesting.evidence import Evidence, plain
from playtesting.host import Host, HostError, allocate_ports, poll_log
from playtesting.maps import place_cells
from playtesting.scenarios import Suite
from playtesting.session import Session
from twisted.conch.telnet import DO, IAC, WONT

TEMP_ROOT = Path(__file__).resolve().parents[1] / ".playtest-runs" / "unit-tests"
TEMP_ROOT.mkdir(parents=True, exist_ok=True)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(self.temp.cleanup)
        self.evidence = Evidence(Path(self.temp.name), ["secret-password"])

    def connection(self, writer):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()

        def serve():
            sock, _ = listener.accept()
            with sock:
                writer(sock)
            listener.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = Client("alice", listener.getsockname()[1], self.evidence, timeout=0.3)
        self.addCleanup(client.close)
        return client

    def test_fragmented_negotiation_utf8_and_ansi(self):
        output = []
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        decoder = Decoder(output.append)
        decoder.makeConnection(SocketTransport(left))
        wire = IAC + DO + b"\x55" + "\x1b[31mcafé\x1b[0m\r\n".encode()
        for byte in wire:
            decoder.dataReceived(bytes([byte]))
        self.assertEqual(plain("".join(output)), "café\n")
        self.assertEqual(right.recv(3), IAC + WONT + b"\x55")

    def test_frame_fragmentation_multiple_frames_and_cursor(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def writer(sock):
            sock.sendall(b"OLD success\r\n")
            gate.wait(2)
            wire = b'__PLAYTEST__{"kind":"armed","token":"other"}\n__PLAYTEST__{"kind":"boundary","token":"new"}\n'
            for byte in wire:
                sock.sendall(bytes([byte]))

        client = self.connection(writer)
        client.expect("OLD")
        cursor = self.evidence.cursor
        gate.set()
        self.assertEqual(client.frame("boundary", "new", cursor)["token"], "new")
        with self.assertRaises(ClientError):
            client.expect("OLD", after=cursor)

    def test_disconnect_and_timeout_fail(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        client = self.connection(lambda sock: gate.wait(2))
        with self.assertRaisesRegex(ClientError, "timeout"):
            client.expect("missing", timeout=0.02)
        gate.set()
        with self.assertRaisesRegex(ClientError, "disconnected"):
            client.expect("missing")

    def test_redacts_outbound_and_inbound_credentials(self):
        self.evidence.event("alice", "send", "connect alice secret-password")
        self.evidence.event("alice", "receive", "secret-password")
        self.evidence.event("alice", "receive", "ws://127.0.0.1:123/?browser-session-token\n")
        self.evidence.write("manifest.json", {"value": "secret-password"})
        for path in Path(self.temp.name).iterdir():
            self.assertNotIn("secret-password", path.read_text())
            self.assertNotIn("browser-session-token", path.read_text())

    def test_secret_split_between_receive_packets_is_redacted(self):
        self.evidence.event("alice", "receive", "before secret-")
        self.evidence.event("alice", "receive", "password after\n")
        text = "".join(event["text"] for event in self.evidence.after())
        self.assertEqual(text, "before [REDACTED] after\n")

    def test_multiline_send_rejected(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        client = self.connection(lambda sock: gate.wait(2))
        with self.assertRaises(ValueError):
            client.send("look\n+sheet")

    def test_jsonl_multiple_requests_bad_json_and_eof(self):
        session = SimpleNamespace(
            host=SimpleNamespace(run_id="test", credentials={"alice": {}}, evidence=self.evidence)
        )
        output = io.StringIO()
        requests = "\n".join(("{bad", "[]", '{"id":1,"op":"read"}', '{"id":2,"op":"read"}'))
        with patch("sys.stdin", io.StringIO(requests)), patch("sys.stdout", output):
            playtest.interactive(session)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([item["id"] for item in responses if item.get("ok")], [1, 2])
        self.assertEqual(sum(item.get("ok") is False for item in responses), 2)

    def test_deliberate_bad_expectation_is_failed_case(self):
        session = SimpleNamespace(send=lambda *args: {"output": "real output"})
        suite = Suite(session)
        self.assertFalse(
            suite.case("injected failure", lambda: suite.command("alice", "look", "absent"))
        )
        self.assertFalse(suite.results[0]["passed"])


class LoginTests(unittest.TestCase):
    def test_login_selects_fixture_character_before_room_and_identity_probes(self):
        host = SimpleNamespace(
            credentials={"alice": {"name": "pt-alice", "password": "test-pass"}},
            ports={"telnet": 1234},
            evidence=MagicMock(),
            action_timeout=5,
            run_id="test-run",
        )
        with (
            patch("playtesting.session.Client") as factory,
            patch("playtesting.session.time.sleep"),
        ):
            client = factory.return_value
            client.send.side_effect = [10, 20, 30]
            client.frame.return_value = {
                "run_id": "test-run",
                "role": "alice",
                "superuser": False,
                "character": 7,
            }
            self.assertIs(Session(host).connect("alice"), client)
        self.assertEqual(
            client.method_calls[:5],
            [
                call.expect(r"[Cc]onnect|\[Placeholder\]"),
                call.send("connect pt-alice test-pass"),
                call.expect(r"enter the game as character", after=10),
                call.send("ic pt-alice"),
                call.expect(r"Playtest .* laboratory", after=20),
            ],
        )
        host.evidence.write.assert_called_once_with(
            "identity-alice.json", client.frame.return_value
        )


class HostTests(unittest.TestCase):
    def test_sqlite_web_and_server_writers_do_not_deadlock_after_reading(self):
        # The browser and Server can both read before writing during logout.
        # Deferred transactions then fail immediately when upgrading a lock,
        # even with a busy timeout. Exercise the generated host settings.
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            host = Host.__new__(Host)
            host.game = Path(directory)
            host.run_id, host.profile = "contention-test", "deterministic"
            host.ports = dict.fromkeys(("telnet", "http", "internal", "websocket", "amp"), 1234)
            (host.game / "server/conf").mkdir(parents=True)
            host.write_settings()
            database = host.game / "test.db3"
            baseline = {
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": str(database),
                    "OPTIONS": {},
                }
            }
            namespace = {"DATABASES": baseline}
            path = host.game / "server/conf/playtest_settings.py"
            # Supply the scaffold's DATABASES without importing game settings.
            exec(compile(path.read_text().partition("\n")[2], str(path), "exec"), namespace)
            options = namespace["DATABASES"]["default"]["OPTIONS"]
            begin = "BEGIN " + options.get("transaction_mode", "DEFERRED")
            connection = sqlite3.connect(database, timeout=1, isolation_level=None)
            self.addCleanup(connection.close)
            connection.execute("CREATE TABLE counter (value INTEGER)")
            connection.execute("INSERT INTO counter VALUES (0)")
            connection.execute(begin)
            connection.execute("SELECT value FROM counter").fetchone()
            started, read = threading.Event(), threading.Event()
            errors = []

            def web_writer():
                other = sqlite3.connect(database, timeout=2, isolation_level=None)
                try:
                    started.set()
                    other.execute(begin)
                    other.execute("SELECT value FROM counter").fetchone()
                    read.set()
                    other.execute("UPDATE counter SET value=value+1")
                    other.commit()
                except sqlite3.OperationalError as error:
                    errors.append(error)
                finally:
                    other.close()

            worker = threading.Thread(target=web_writer)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                read.wait(0.1)
                connection.execute("UPDATE counter SET value=value+1")
                connection.commit()
            finally:
                connection.rollback()
                worker.join(3)
                value = connection.execute("SELECT value FROM counter").fetchone()
                connection.close()
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(value, (2,))
            self.assertEqual(baseline["default"]["OPTIONS"], {})

    def test_host_constructor_failure_has_environment_exit_code(self):
        args = SimpleNamespace(startup_timeout=1, action_timeout=1, shutdown_timeout=1)
        with (
            patch("playtest.Host", side_effect=HostError("missing launcher")),
            patch("sys.stderr", io.StringIO()),
        ):
            self.assertEqual(playtest.run_host(args, "normal"), 2)

    def test_transient_log_unavailability_does_not_mask_other_io_errors(self):
        path = MagicMock()
        path.read_text.side_effect = [
            OSError(getattr(errno, "ENODATA", 61), "No data available"),
            "ready",
            PermissionError(13, "denied"),
        ]
        self.assertEqual(poll_log(path), "")
        self.assertEqual(poll_log(path), "ready")
        with self.assertRaises(PermissionError):
            poll_log(path)

    def test_control_frames_preserve_comment_markup_through_output_processing(self):
        from playtesting.support.runtime import frame

        session = MagicMock()
        comment = "{actor} $You() |rCOLOR|n <script>literal</script>"
        frame(session, "state", "nonce", comment=comment)
        wire = session.msg.call_args.kwargs["text"]
        self.assertNotIn("|", wire)
        self.assertNotIn("<", wire)
        self.assertNotIn("$", wire)
        self.assertEqual(json.loads(wire.removeprefix("__PLAYTEST__"))["comment"], comment)

    def test_binding_race_retries_with_new_ports_and_archives_old_log(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            host = Host.__new__(Host)
            host.game, host.run_id, host.owned = Path(directory), "test", {123: 1}
            host.startup_timeout = 1
            host.ports = allocate_ports()
            (host.game / "server/logs").mkdir(parents=True)
            host.prepare = MagicMock()
            host.discover = MagicMock()
            host.stop = MagicMock()
            host.write_settings = MagicMock()
            host.manifest = MagicMock()
            attempts = []

            def command(*args):
                attempts.append(args)
                (host.game / "launcher.log").write_text("start")
                log = host.game / "server/logs/portal.log"
                if len(attempts) == 1:
                    log.write_text("Couldn't listen on: address already in use")
                else:
                    log.write_text("started")
                    (host.game / "fixtures.json").write_text("{}")
                    (host.game / "ready.json").write_text(
                        json.dumps({"run_id": "test", "server_pid": 123})
                    )

            host.command = command
            old_ports = host.ports.copy()
            with patch("playtesting.host.socket.create_connection", return_value=MagicMock()):
                host.start()
            self.assertEqual(len(attempts), 2)
            self.assertNotEqual(host.ports, old_ports)
            self.assertTrue((host.game / "server/logs/portal.attempt-0.txt").exists())
            host.stop.assert_called_once()

    def test_cleanup_refuses_changed_process_directory(self):
        host = Host.__new__(Host)
        host.game, host.shutdown_timeout = Path.cwd(), 0
        host.discover = MagicMock()
        host.command = MagicMock()
        process = MagicMock()
        process.pid = 123
        host.owned = {123: 1}
        process.cwd.return_value = str(Path.cwd().parent)
        host.alive = lambda: [process]
        with (
            patch("playtesting.host.process_identity", return_value=1),
            self.assertRaisesRegex(HostError, "changed process ownership"),
        ):
            host.stop()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_ports_distinct_and_local_bindable(self):
        ports = allocate_ports()
        self.assertEqual(len(set(ports.values())), 5)
        for port in ports.values():
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))

    def test_reload_waits_out_a_partly_written_ready_marker(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            host = Host.__new__(Host)
            host.game, host.run_id, host.owned = Path(directory), "test", {}
            host.startup_timeout = 5
            marker = host.game / "ready.json"
            marker.write_text(json.dumps({"run_id": "test", "server_pid": 1}))
            host.command = MagicMock()
            host.manifest = MagicMock()
            polls = []

            def discover():
                polls.append(1)
                if len(polls) == 1:
                    # The new server has opened the marker but not written it yet.
                    marker.write_text("")
                else:
                    host.owned[2] = 1
                    marker.write_text(json.dumps({"run_id": "test", "server_pid": 2}))

            host.discover = discover
            with patch("playtesting.host.time.sleep"):
                host.reload()
            host.command.assert_called_once_with("reload")
            host.manifest.assert_called_once_with()
            self.assertGreaterEqual(len(polls), 2)

    def test_ready_marker_is_published_atomically(self):
        from playtesting.support.bootstrap import publish_ready

        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            marker = Path(directory) / "ready.json"
            with patch("playtesting.support.bootstrap.os.replace", wraps=os.replace) as replace:
                publish_ready(marker, {"run_id": "test", "server_pid": 7})
            partial, target = replace.call_args.args
            self.assertEqual(Path(target), marker)
            self.assertNotEqual(Path(partial), marker)
            self.assertEqual(Path(partial).parent, marker.parent)
            self.assertEqual(json.loads(marker.read_text()), {"run_id": "test", "server_pid": 7})
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["ready.json"])

    def test_missing_fixture_marker_refuses_hook(self):
        from playtesting.support import runtime

        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            settings = SimpleNamespace(
                GAME_DIR=directory,
                PLAYTEST_RUN_ID="test",
                TELNET_INTERFACES=["127.0.0.1"],
                WEBSERVER_INTERFACES=["127.0.0.1"],
                WEBSOCKET_CLIENT_INTERFACE="127.0.0.1",
                AMP_INTERFACE="127.0.0.1",
            )
            with (
                patch.object(runtime, "settings", settings),
                self.assertRaisesRegex(RuntimeError, "runner-created"),
            ):
                runtime.guard()
            marker = Path(directory) / ".playtest-host.json"
            marker.write_text(
                json.dumps({"run_id": "test", "game": str(Path(directory).resolve())})
            )
            with patch.object(runtime, "settings", settings):
                runtime.guard()
                settings.TELNET_INTERFACES = ["0.0.0.0"]
                with self.assertRaisesRegex(RuntimeError, "localhost"):
                    runtime.guard()

    def test_cleanup_never_terminates_reused_pid(self):
        host = Host.__new__(Host)
        host.owned = {123: 1.0}
        process = SimpleNamespace(create_time=lambda: 2.0)
        with (
            patch("playtesting.host.psutil.Process", return_value=process),
            patch("playtesting.host.process_identity", return_value=2.0),
        ):
            self.assertEqual(host.alive(), [])

    def test_linux_clock_adjustment_does_not_hide_owned_process(self):
        host = Host.__new__(Host)
        host.owned = {123: 1234}
        process = SimpleNamespace(pid=123, create_time=lambda: 9999999999, status=lambda: "running")
        stat = "123 (test (with spaces)) " + " ".join(["S", *(["0"] * 18), "1234", "0"])
        with (
            patch("playtesting.host.sys.platform", "linux"),
            patch("playtesting.host.Path.read_text", return_value=stat),
            patch("playtesting.host.psutil.Process", return_value=process),
        ):
            self.assertEqual(host.alive(), [process])

    def test_discover_checks_cwd_time_and_command(self):
        host = Host.__new__(Host)
        host.game, host.started, host.owned = Path.cwd(), 100, {}
        host.boot_started = 0
        owned = SimpleNamespace(
            pid=123,
            create_time=lambda: 101,
            cwd=lambda: str(Path.cwd()),
            cmdline=lambda: ["evennia", "server"],
        )
        foreign = SimpleNamespace(
            pid=456,
            create_time=lambda: 101,
            cwd=lambda: str(Path.cwd().parent),
            cmdline=lambda: ["evennia", "server"],
        )
        with (
            patch("playtesting.host.psutil.process_iter", return_value=[owned, foreign]),
            patch("playtesting.host.process_identity", return_value=101),
        ):
            host.discover()
        self.assertEqual(host.owned, {123: 101})

    def test_runner_environment_failure_returns_two_and_cleans(self):
        with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
            evidence = Evidence(Path(directory))
            host = SimpleNamespace(
                directory=directory,
                artifacts=Path(directory),
                evidence=evidence,
                start=lambda: (_ for _ in ()).throw(HostError("injected setup failure")),
            )
            stopped = []
            host.stop = lambda: stopped.append(True)
            args = SimpleNamespace(
                startup_timeout=1,
                action_timeout=1,
                shutdown_timeout=1,
                mode="run",
                browser=False,
                profile="normal",
            )
            with patch("playtest.Host", return_value=host), patch("sys.stderr", io.StringIO()):
                self.assertEqual(playtest.run_host(args, "normal"), 2)
            self.assertEqual(stopped, [True])

    def test_failed_scenario_returns_one_and_empty_suite_returns_two(self):
        for cases, code in (
            ([{"name": "deliberately bad expectation", "passed": False}], 1),
            ([], 2),
        ):
            with tempfile.TemporaryDirectory(dir=TEMP_ROOT) as directory:
                host = SimpleNamespace(
                    directory=directory,
                    artifacts=Path(directory),
                    evidence=Evidence(Path(directory)),
                    start=lambda: None,
                    stop=MagicMock(),
                )
                args = SimpleNamespace(
                    startup_timeout=1,
                    action_timeout=1,
                    shutdown_timeout=1,
                    mode="run",
                    browser=False,
                    profile="normal",
                )
                with (
                    patch("playtest.Host", return_value=host),
                    patch("playtesting.scenarios.run_rp", return_value=cases),
                    patch("sys.stderr", io.StringIO()),
                ):
                    self.assertEqual(playtest.run_host(args, "normal"), code)
                host.stop.assert_called_once()

    def test_real_process_cwd_is_inspectable(self):
        import psutil

        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            cwd=Path.cwd(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        try:
            self.assertEqual(Path(psutil.Process(process.pid).cwd()).resolve(), Path.cwd())
        finally:
            process.terminate()
            process.wait(timeout=3)


def tile(name, x, y, sprite="", portals=(), blend=None):
    return {
        "room_name": name,
        "x": x,
        "y": y,
        "sprite_url": sprite,
        "portals": list(portals),
        "blend": blend,
    }


def cell(kind, x, y, size=32, src=""):
    return {"kind": kind, "x": x, "y": y, "w": size, "h": size, "src": src}


class MapGeometryTests(unittest.TestCase):
    """The live map's drawn-cell geometry check, on synthetic layouts."""

    BOX = MappingProxyType({"x": 0, "y": 0, "width": 1000, "height": 1000})
    TILES = (
        tile("North", 0, 1, "/hills.png"),
        tile("South", 0, 0, "/urban.png"),
        tile("Portal", 1, 0, portals=[{"plane_id": 3, "destination_name": "Inside"}]),
        tile("Fallback", 1, 1),
    )

    def test_adjacent_north_up_grid_is_placed(self):
        cells = [
            cell("sprite", 100, 100, src="/hills.png"),
            cell("sprite", 100, 132, src="/urban.png"),
            cell("portal", 132, 132),
            cell("blank", 132, 100),
        ]
        layout, by_room = place_cells(cells, self.BOX, self.TILES)
        self.assertEqual(
            layout["cells"],
            {"North": [0, 0], "South": [0, 1], "Portal": [1, 1], "Fallback": [1, 0]},
        )
        self.assertEqual(by_room["Portal"]["kind"], "portal")

    def test_south_drawn_above_north_fails(self):
        cells = [
            cell("sprite", 100, 132, src="/hills.png"),
            cell("sprite", 100, 100, src="/urban.png"),
            cell("portal", 132, 100),
            cell("blank", 132, 132),
        ]
        with self.assertRaises(AssertionError):
            place_cells(cells, self.BOX, self.TILES)

    def test_cells_one_pixel_apart_fail(self):
        # evennia-maps 0.3.0 placed 32-pixel tiles at raw grid coordinates.
        cells = [
            cell("sprite", 100, 99, src="/hills.png"),
            cell("sprite", 100, 100, src="/urban.png"),
            cell("portal", 101, 100),
            cell("blank", 101, 99),
        ]
        with self.assertRaises(AssertionError):
            place_cells(cells, self.BOX, self.TILES)

    def test_clipped_paths_are_counted_but_not_measured(self):
        box = {"x": 0, "y": 0, "width": 600, "height": 600}
        cells = [
            cell("sprite", 0, 0, 512, "/hills.png"),
            cell("sprite", 0, 512, 512, "/urban.png"),
            {"kind": "portal", "x": 0, "y": 0, "w": 0, "h": 0, "src": ""},
            # Leaflet clips to the map plus 10% padding, so a cut path overhangs it.
            {"kind": "blank", "x": 512, "y": 0, "w": 148, "h": 512, "src": ""},
        ]
        layout, by_room = place_cells(cells, box, self.TILES)
        self.assertEqual(layout["unmeasured_clipped"], 2)
        self.assertEqual(set(by_room), {"North", "South"})

    def test_outlines_are_placed_and_measured_past_the_edge(self):
        crisp = {"rank": None, "corners": []}
        tiles = [{**each, "blend": crisp} for each in self.TILES]
        cells = [
            cell("outline", 100, -20),
            cell("outline", 100, 12),
            cell("portal", 132, 12),
            cell("outline", 132, -20),
        ]
        layout, by_room = place_cells(cells, self.BOX, tiles)
        self.assertEqual(layout["cells"]["North"], [0, 0])
        self.assertEqual({name: at["kind"] for name, at in by_room.items()}["South"], "outline")
        self.assertEqual(len(by_room), 4)
        with self.assertRaises(AssertionError):
            place_cells(cells, self.BOX, self.TILES)  # the feed says sprites

    def test_a_layout_that_fits_twice_fails(self):
        # Three outlines in a row with one unmeasured: which end is missing?
        crisp = {"rank": None, "corners": []}
        tiles = [tile(name, x, 0, blend=crisp) for x, name in enumerate("ABC")]
        cells = [
            cell("outline", 100, 100),
            cell("outline", 132, 100),
            cell("outline", 0, 0, size=0),
        ]
        with self.assertRaisesRegex(AssertionError, "2 grid placements"):
            place_cells(cells, self.BOX, tiles)

    def test_a_missing_cell_fails(self):
        cells = [
            cell("sprite", 100, 100, src="/hills.png"),
            cell("sprite", 100, 132, src="/urban.png"),
        ]
        with self.assertRaises(AssertionError):
            place_cells(cells, self.BOX, self.TILES)

    def test_maps_suite_requires_a_browser_run(self):
        for argv in (
            ["run", "--suite", "maps", "--no-browser"],
            ["interactive", "--suite", "maps"],
        ):
            with (
                self.subTest(argv=argv),
                patch("sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                playtest.main(argv)

    def test_places_suite_accepts_a_focused_no_browser_run(self):
        with patch("playtest.run_host", return_value=0) as run_host:
            self.assertEqual(
                playtest.main(
                    ["run", "--suite", "places", "--profile", "deterministic", "--no-browser"]
                ),
                0,
            )
        run_host.assert_called_once()


if __name__ == "__main__":
    unittest.main()
