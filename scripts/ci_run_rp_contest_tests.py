# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Run Contest seams in a disposable host with verified partner presence.

Run after ci_install_contribs.py in a fresh venv. Repeat --absent for each
partner excluded from installation. Named real-partner cases must run, not
skip, when their package is expected. A positive test count is mandatory.
"""

import argparse
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from ci_run_partner_tests import LINKS_TEST_RUNNER, race_exit_code, test_exit_code

PARTNERS = (
    "evennia_scenes",
    "evennia_rptracker",
    "evennia_rp_chargen",
    "evennia_npcs",
    "evennia_social",
)
PROFILE_TEST = (
    "ProfileContractTests.test_expected_optional_partners_match_registration_and_installation"
)
REQUIRED_MODULES = {
    "ProfileContractTests": "evennia_rp_contest.tests.test_integrations",
    "ServiceTests": "evennia_rp_contest.tests.test_services",
    "CommandTests": "evennia_rp_contest.tests.test_commands",
    "ParsingTests": "evennia_rp_contest.tests.test_parsing",
    "ScenesTests": "evennia_rp_contest.tests.test_integrations",
    "TrackerTests": "evennia_rp_contest.tests.test_integrations",
    "ChargenTests": "evennia_rp_contest.tests.test_integrations",
    "NPCContestTests": "evennia_rp_contest.tests.test_integrations",
    "IgnoreTests": "evennia_rp_contest.tests.test_integrations",
    "PlaytestSnapshotTests": "evennia_rp_contest.tests.test_snapshot",
    "ContestRaceTests": "evennia_rp_contest.tests.test_concurrency",
    "PopulatedUpgradeTests": "evennia_rp_contest.tests.test_upgrade",
}
REQUIRED_CORE = (
    "ServiceTests.test_opposed_consent_resolves_once_and_draw_uses_margin_sign",
    "ServiceTests.test_opposed_win_uses_signed_margin_even_when_kernel_grade_is_discordant",
    "ServiceTests.test_opposed_refusal_and_cancellation_do_not_roll_or_record",
    "ServiceTests.test_guests_cannot_start_shared_contests",
    "ServiceTests.test_opposed_ttl_expires_old_pending_invites",
    "ServiceTests.test_one_pending_invitation_per_direction_until_it_ends",
    "CommandTests.test_contest_command_lists_answers_and_refuses_room_characters",
    "CommandTests.test_contest_lookup_is_room_scoped_and_cmdset_registers_it",
    "CommandTests.test_contest_lookup_skips_characters_the_caller_cannot_see",
    "CommandTests.test_opposed_public_history_hides_ratings_and_review_keeps_detail",
    "ParsingTests.test_opposed_invite_and_answer_parse_distinct_approaches",
)
REQUIRED_BY_PARTNER = {
    "evennia_scenes": (
        "ScenesTests.test_scene_close_resume_and_replayed_signal_only_expire_old_invites",
        "ScenesTests.test_scene_archive_and_delete_expire_and_detach_invite_attribution",
    ),
    "evennia_rptracker": (
        "TrackerTests.test_actual_session_signal_closes_setters_challenges",
        "TrackerTests.test_opposed_expiry_uses_room_session_end_time_and_ignores_channels",
    ),
    "evennia_rp_chargen": (
        "ChargenTests.test_opposed_resolution_locks_both_finalized_sheets",
        "ChargenTests.test_failed_opposed_record_hook_rolls_back_both_lock_caches_and_callbacks",
    ),
    "evennia_npcs": (
        "NPCContestTests.test_virtual_npc_participant_updates_activity_only_after_resolution",
        "NPCContestTests.test_one_controller_can_switch_between_two_npc_subjects_to_answer",
    ),
    "evennia_social": ("IgnoreTests.test_ignore_crossings_block_issue_and_answer_without_rolling",),
}
REQUIRED_RACES = (
    "ContestRaceTests.test_answer_race_commits_one_resolution",
    "ContestRaceTests.test_scene_close_racing_answer_has_one_ordered_result",
    "ContestRaceTests.test_ignore_writer_racing_answer_has_one_ordered_result",
)
REQUIRED_ALL_PRESENT = (
    "PlaytestSnapshotTests.test_snapshot_projects_opposed_records_for_either_subject_once",
)
REQUIRED_UPGRADE = (
    "PopulatedUpgradeTests.test_legacy_ordinary_and_bound_records_survive_opposed_migration",
)


def required_method_exit_code(result, required_methods, *, check_exit=True):
    """Require each expected method to have a verbose, successful test row."""
    if check_exit:
        code = test_exit_code(result)
        if code:
            return code
    elif result.returncode:
        return result.returncode
    lines = result.stdout.splitlines()
    for required in required_methods:
        class_name, method = required.split(".", 1)
        module = REQUIRED_MODULES.get(class_name)
        full_name = f"{module}.{class_name}.{method}" if module else ""
        row = f"{method} ({full_name}) ... ok"
        # Django's final migration progress line can share a line with the
        # first verbose test result when the launcher's streams are combined.
        matches = [
            line
            for line in lines
            if line == row or (line.lstrip().startswith("Applying ") and line.endswith(row))
        ]
        if len(matches) != 1:
            print(
                f"Expected {required} to run and pass exactly once; found {matches or 'no test row'}",
                file=sys.stderr,
            )
            return 1
    return 0


def _launch(launcher, game, settings_name, labels):
    return subprocess.run(
        [launcher, "test", "--settings", settings_name, "--verbosity=2", *labels],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _race_launch(launcher, game, settings_name):
    return subprocess.run(
        [
            launcher,
            "test",
            "--noinput",
            "--settings",
            settings_name,
            "--verbosity=2",
            "evennia_rp_contest.tests.test_concurrency.ContestRaceTests",
        ],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _upgrade_launch(launcher, game, settings_name):
    return subprocess.run(
        [
            launcher,
            "test",
            "--noinput",
            "--settings",
            settings_name,
            "--verbosity=2",
            "evennia_rp_contest.tests.test_upgrade.PopulatedUpgradeTests"
            ".test_legacy_ordinary_and_bound_records_survive_opposed_migration",
        ],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_dir", type=Path)
    parser.add_argument("--absent", action="append", default=[], choices=PARTNERS)
    parser.add_argument(
        "--kernel-only",
        action="store_true",
        help="Register Contest with exactly its Links and Rules hard dependencies.",
    )
    parser.add_argument(
        "--serial-races",
        action="store_true",
        help="Run named file-backed serial races and the populated upgrade after the suite.",
    )
    args = parser.parse_args(argv)
    absent = set(args.absent)
    if args.kernel_only:
        if absent:
            parser.error("--kernel-only determines its own absent partner set")
        absent = set(PARTNERS)
    for partner in PARTNERS:
        present = find_spec(partner) is not None
        if present == (partner in absent):
            parser.error(
                f"{partner} expected {'absent' if partner in absent else 'installed'} "
                "but physical package presence disagrees"
            )
    game = args.game_dir.resolve()
    if not (game / "server/conf/settings.py").is_file():
        parser.error(f"no disposable game settings in {game}")
    launcher = shutil.which("evennia")
    if not launcher:
        parser.error("evennia is not on PATH")

    expected = {partner: partner not in absent for partner in PARTNERS}
    settings = f"from server.conf.settings import *\nRP_CONTEST_EXPECTED_PARTNERS = {expected!r}\n"
    if args.kernel_only:
        settings += (
            "INSTALLED_APPS += ['evennia_links', 'evennia_rp_rules', 'evennia_rp_contest']\n"
            "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
            + LINKS_TEST_RUNNER
            + "RP_CONTEST_KERNEL_ONLY = True\n"
        )
    (game / "server/conf/contest_test_settings.py").write_text(settings, encoding="utf-8")
    result = _launch(
        launcher,
        game,
        "contest_test_settings.py",
        ["evennia_rp_contest"],
    )
    required = [PROFILE_TEST, *REQUIRED_CORE]
    for partner, methods in REQUIRED_BY_PARTNER.items():
        if expected[partner]:
            required.extend(methods)
    if not absent:
        required.extend(REQUIRED_ALL_PRESENT)
    code = required_method_exit_code(result, required)
    if code:
        print(result.stdout, file=sys.stderr)
        return code
    if args.serial_races:
        if absent:
            parser.error("serial races require the all-present partner profile")
        race_name = "contest_races.sqlite3"
        (game / "server/conf/contest_race_settings.py").write_text(
            "from server.conf.contest_test_settings import *\n"
            "from copy import deepcopy\n"
            "DATABASES = deepcopy(DATABASES)\n"
            f"DATABASES['default']['TEST'] = {{'NAME': {str(game / race_name)!r}}}\n",
            encoding="utf-8",
        )
        races = _race_launch(launcher, game, "contest_race_settings.py")
        race_code = race_exit_code(races)
        if race_code:
            return race_code
        race_code = required_method_exit_code(races, REQUIRED_RACES, check_exit=False)
        if race_code:
            return race_code
        upgrade_name = "contest_upgrade.sqlite3"
        (game / "server/conf/contest_upgrade_settings.py").write_text(
            "from server.conf.contest_test_settings import *\n"
            "from copy import deepcopy\n"
            "DATABASES = deepcopy(DATABASES)\n"
            f"DATABASES['default']['TEST'] = {{'NAME': {str(game / upgrade_name)!r}}}\n"
            "RP_CONTEST_UPGRADE_TESTS = True\n",
            encoding="utf-8",
        )
        upgrade = _upgrade_launch(launcher, game, "contest_upgrade_settings.py")
        upgrade_code = required_method_exit_code(upgrade, REQUIRED_UPGRADE)
        if upgrade_code:
            return upgrade_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
