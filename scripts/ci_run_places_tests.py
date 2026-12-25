# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Run Places partner, migration and concurrency checks in a disposable game."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from ci_install_contribs import pip_install_command
from ci_run_partner_tests import race_exit_code, test_exit_code

REPO_ROOT = Path(__file__).resolve().parent.parent
OPTIONAL_PARTNERS = (
    "evennia_building",
    "evennia_scenes",
    "evennia_rptracker",
    "evennia_npcs",
    "evennia_social",
    "evennia_rp_crafting",
    "evennia_accessibility",
    "evennia_rp_contest",
)
ALLOWED_ABSENT = frozenset(OPTIONAL_PARTNERS)
FILE_BACKED_SKIP = "file-backed test database"
POSTGRES_CASES = (
    "test_building_anchor_first_reservation_releases_property_on_place_busy",
    "test_real_npc_control_and_first_scene_appearance_allow_no_key_capture",
    "test_opposed_identity_reservation_allows_pc_table_capture",
    "test_opposed_npc_identity_reservation_allows_first_appearance_capture",
    "test_persisted_scene_close_expires_opposed_answer_at_scene_lock",
)


def _prepare_game(game: Path, absent: tuple[str, ...], *, standalone: bool) -> None:
    """Copy the real ordered sandbox listener and write a bare settings overlay."""
    game.joinpath("ci_places_partner_tests.py").write_text(
        (REPO_ROOT / "scripts/ci_places_partner_tests.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    sandbox = game / "world" / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    for name in ("__init__.py", "apps.py", "glue.py"):
        source = REPO_ROOT / "example_game/world/sandbox" / name
        (sandbox / name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    (game / "server/conf/places_test_settings.py").write_text(
        "from server.conf.settings import *\n"
        "INSTALLED_APPS = list(INSTALLED_APPS)\n"
        + ("INSTALLED_APPS += ['evennia_links', 'evennia_posing']\n" if standalone else "")
        + "INSTALLED_APPS += ['world.sandbox.apps.SandboxConfig']\n"
        + f"PLACES_ABSENT_PARTNERS = {absent!r}\n"
        + "LINKS_ROOM_PERMISSION = None\n"
        + "LINKS_ROOM_OWNER = None\n"
        + "LINKS_ROOM_LOCK = None\n"
        + "NPCS_REVEALED = True\nNPCS_FROZEN = False\nNPCS_ALLOW_FULL_PUPPET = True\n"
        + "NPCS_TYPECLASS = 'ci_places_partner_tests.PlacesNPC'\n"
        + "OPTIONS_ACCOUNT_DEFAULT = {\n"
        + "    **globals().get('OPTIONS_ACCOUNT_DEFAULT', {}),\n"
        + "    'show_pose_headers': ('Show pose headers.', 'Boolean', True),\n"
        + "    'pose_header_format': ('Pose header format.', 'Text', '--- {name} ---'),\n"
        + "    'pose_separator': ('Pose separator.', 'Text', ''),\n"
        + "    'highlight_enabled': ('Highlight names.', 'Boolean', False),\n"
        + "    'highlight_self_color': ('Self color.', 'Color', 'w'),\n"
        + "    'highlight_others_color': ('Other color.', 'Color', 'c'),\n"
        + "}\n"
        + "TEST_RUNNER = 'evennia_links.testing.TestRunner'\n"
        + "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n",
        encoding="utf-8",
    )


def _run(
    launcher: str, game: Path, settings: str, labels: list[str]
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [launcher, "test", "--settings", settings, "--verbosity=2", *labels],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _passed(
    stdout: str,
    class_name: str,
    method: str,
    *,
    module: str = "ci_places_partner_tests",
) -> bool:
    """Return whether verbose test output shows this case passing exactly once.

    A test with a docstring prints it on a second line, before the outcome, and
    unfinished migration output can share the first line.
    """
    name = re.escape(f"{method} ({module}.{class_name}.{method})")
    return len(re.findall(rf"{name}(?:\n[^\n]*)? \.\.\. ok$", stdout, re.MULTILINE)) == 1


def _write_race_settings(game: Path) -> None:
    db_path = str(game / "places-races.sqlite3")
    (game / "server/conf/places_race_settings.py").write_text(
        "from copy import deepcopy\n"
        "from server.conf.places_test_settings import *\n"
        "DATABASES = deepcopy(DATABASES)\n"
        f"DATABASES['default']['TEST'] = {{'NAME': {db_path!r}}}\n",
        encoding="utf-8",
    )


def _write_postgres_settings(game: Path, port: str, password: str) -> None:
    (game / "server/conf/places_postgres_settings.py").write_text(
        "from copy import deepcopy\n"
        "from server.conf.places_test_settings import *\n"
        "DATABASES = deepcopy(DATABASES)\n"
        "DATABASES['default'].update({\n"
        "    'ENGINE': 'django.db.backends.postgresql',\n"
        "    'NAME': 'places_ci', 'USER': 'places_ci',\n"
        f"    'PASSWORD': {password!r}, 'HOST': '127.0.0.1', 'PORT': {port!r},\n"
        "})\n"
        "LINKS_ROOM_LOCK = 'evennia_building.access.lock_room_state'\n"
        "RP_RULES_SUBJECT_ADAPTER = 'ci_places_partner_tests.contest_stat_adapter'\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_dir", type=Path)
    parser.add_argument("--standalone", action="store_true")
    parser.add_argument("--absent", action="append", default=[], choices=sorted(ALLOWED_ABSENT))
    parser.add_argument("--serial-races", action="store_true")
    parser.add_argument("--upgrade", action="store_true")
    parser.add_argument("--postgres-contention", action="store_true")
    args = parser.parse_args(argv)
    if args.standalone and args.absent:
        parser.error("--standalone selects its complete optional-partner absence set")
    if args.postgres_contention and args.standalone:
        parser.error("PostgreSQL contention uses the all-partners profile")

    game = args.game_dir.resolve()
    if not (game / "server/conf/settings.py").is_file():
        parser.error("Supply an initialized disposable game directory")
    launcher = shutil.which("evennia")
    if launcher is None:
        parser.error("evennia is not on PATH")
    absent = tuple(OPTIONAL_PARTNERS if args.standalone else sorted(args.absent))
    for label in absent:
        if find_spec(label) is not None:
            parser.error(f"{label} is importable; use a fresh profile with it excluded")

    _prepare_game(game, absent, standalone=args.standalone)
    result = _run(launcher, game, "places_test_settings.py", ["ci_places_partner_tests"])
    code = test_exit_code(result)
    if code:
        return code
    if not _passed(
        result.stdout,
        "PlacePartnerSeams",
        "test_selected_partners_are_physically_absent_and_unregistered",
    ):
        print("The selected absence check did not run and pass exactly once.", file=sys.stderr)
        return 1
    if "evennia_npcs" in absent:
        expected_class = "PlacePartnerSeams"
        expected_method = "test_table_talk_uses_seat_audience_and_fixed_murmur"
    else:
        expected_class = "PlacePartnerSeams"
        expected_method = "test_virtual_and_full_npc_commands_use_matching_session_receipt"
    if not _passed(result.stdout, expected_class, expected_method):
        print(
            f"Expected Places session seam did not run and pass: {expected_method}", file=sys.stderr
        )
        return 1

    if args.serial_races:
        _write_race_settings(game)
        result = _run(
            launcher, game, "places_race_settings.py", ["evennia_posing.test_places_concurrency"]
        )
        code = race_exit_code(result)
        if code:
            return code
    if args.upgrade:
        result = _run(
            launcher,
            game,
            "places_test_settings.py",
            ["evennia_posing.test_places_upgrade.PlacesInitialMigrationTests"],
        )
        code = test_exit_code(result)
        if code:
            return code
        if not _passed(
            result.stdout,
            "PlacesInitialMigrationTests",
            "test_populated_partner_predecessors_install_places_defaults",
            module="evennia_posing.test_places_upgrade",
        ):
            print(
                "The populated partner predecessor upgrade case did not pass exactly once.",
                file=sys.stderr,
            )
            return 1
    if args.postgres_contention:
        port = os.environ.get("PLACES_POSTGRES_PORT")
        password = os.environ.get("PLACES_POSTGRES_PASSWORD")
        if not port or not password:
            print("PostgreSQL service port and password are required.", file=sys.stderr)
            return 2
        subprocess.run(
            [*pip_install_command(), "psycopg[binary]>=3.2,<4"],
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            check=True,
        )
        _write_postgres_settings(game, port, password)
        # Evennia reads ServerConfig on import, so its table must exist first.
        subprocess.run(
            [
                sys.executable,
                "-m",
                "django",
                "migrate",
                "--settings=server.conf.places_postgres_settings",
                "--noinput",
                "--verbosity=0",
                "--skip-checks",
            ],
            cwd=game,
            stdin=subprocess.DEVNULL,
            check=True,
        )
        result = _run(
            launcher,
            game,
            "places_postgres_settings.py",
            [
                f"ci_places_partner_tests.PostgresRoomReservationSeams.{case}"
                for case in POSTGRES_CASES
            ],
        )
        code = test_exit_code(result)
        if code:
            return code
        for case in POSTGRES_CASES:
            if not _passed(result.stdout, "PostgresRoomReservationSeams", case):
                print(f"PostgreSQL Places seam did not pass exactly once: {case}", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
