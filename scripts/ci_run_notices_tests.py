# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Run real installed/physically absent notice partner profiles."""

import argparse
import importlib.metadata
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from email import message_from_bytes
from importlib.util import find_spec
from pathlib import Path
from zipfile import ZipFile

from ci_install_contribs import pip_install_command
from ci_run_partner_tests import LINKS_TEST_RUNNER, test_exit_code

MIXED_BASE = "a6ea957ce9ce5ca7b76a52a58e466ea17722144d"
MIXED_VERSIONS = {
    "scenes": ("0.8.4", "0.8.6"),
    "lore": ("0.10.5", "0.10.7"),
    "plots": ("0.8.2", "0.8.4"),
    "notices": ("0.1.2", "0.1.4"),
}
ABSENT_PLOTS_RENDER_LABEL = "evennia_scenes.test_plot_backlinks.PlotBacklinkRenderTests.test_absent_plots_renders_empty_links"

FOCUSED_LABELS = {
    "evennia_calendar": (
        "evennia_calendar.test_notice_adapter",
        "evennia_calendar.test_notice_concurrency",
        "evennia_calendar.test_notice_repairs",
        "evennia_calendar.tests.TestNotices",
    ),
    "evennia_lore": (
        "evennia_lore.test_notice_adapter",
        "evennia_lore.test_notice_concurrency",
        "evennia_lore.test_layers.TestAffirmation",
        "evennia_lore.test_layers.TestSealedNotes.test_unseal_publishes_settles_and_tells_every_holder",
        "evennia_lore.test_layers.TestSealedLoreReminder",
    ),
    "evennia_moderation": (
        "evennia_moderation.test_notice_adapter",
        "evennia_moderation.test_notice_concurrency",
        "evennia_moderation.test_notice_privacy",
        "evennia_moderation.tests.TestReferrals.test_approval_notice_and_referral_history_survive_allowance_reset",
        "evennia_moderation.tests.TestReferrals.test_decline_reason_is_staff_choice",
        "evennia_moderation.tests.TestCommands.test_private_and_shared_decline_keep_referrer_notice_choice",
    ),
}


TOPICS_PROFILES = {
    "lore": (("lore",), "test_lore_major_promotion_and_public_metadata_only"),
    "plots": (("plots",), "test_plots_alone_discover_major_tags"),
    "calendar": (("calendar",), "test_stopped_generation_cannot_replay"),
    "regions": (("lore", "regions"), "test_region_namespace_collision_is_lore_only"),
    "calendar-scenes": (("calendar", "scenes"), "test_calendar_scene_direct_link_and_privacy"),
    "calendar-boards": (
        ("calendar", "boards"),
        "test_calendar_boards_direct_link_and_post_archive",
    ),
    "plots-scenes": (("plots", "scenes"), "test_preference_matrix_selects_one_native_group"),
    "plots-boards": (("plots", "boards"), "test_plots_board_direct_link"),
    "social": (
        ("lore", "social", "posing"),
        "test_social_profile_theme_offers_private_topic_follow_action",
    ),
}
TOPICS_BOARD_OCCURRENCE_TESTS = {
    "calendar-boards": (
        "test_calendar_linked_post_transfers_board_summary_to_scoped_topic",
        "test_old_boards_capability_uses_exact_legacy_topic_projection",
        "test_scoped_topic_read_restoration_settles_unsubscribed_board_post",
        "test_shared_topic_group_hints_only_the_eligible_exact_session_once",
        "test_pruned_board_winner_keeps_unbound_topic_path_until_reversal",
        "test_multi_character_topic_winner_without_board_subscription_stays_deterministic",
        "test_failed_fresh_topic_cohort_marks_only_its_fresh_outbox",
        "test_settled_transferred_board_duplicate_does_not_hold_a_new_slot",
    ),
    "plots-boards": (
        "test_old_boards_capability_preserves_native_plot_topic_receipt",
        "test_native_scoped_retry_and_read_restore_for_shared_character",
        "test_native_board_winner_reverses_with_only_saved_topic_path",
        "test_native_plot_partial_defer_can_complete_exact_second_viewer",
        "test_legacy_shared_topic_sibling_clear_preserves_reversible_grant",
        "test_board_callback_probes_pending_native_plot_before_topics_dispatch",
        "test_consumed_board_off_marker_does_not_block_late_topic_in_frozen_gap",
        "test_native_plot_winner_does_not_suppress_independent_board_post_alert",
        "test_topics_winner_transfers_an_unattempted_board_summary_for_linked_post",
        "test_late_topic_uses_current_boards_preference_for_quiet_winner",
        "test_read_before_whole_plot_link_does_not_create_topic_receipt_or_hint",
        "test_own_board_post_does_not_create_topic_receipt_after_plot_link",
        "test_attempted_board_hint_is_terminal_when_plot_links_later",
        "test_board_winner_reactivates_the_same_receipt_after_topic_transfer",
    ),
}
TOPICS_TEST = "evennia_notices.tests.test_topic_routing.TopicRoutingTests"
TOPICS_SOURCE = "evennia_notices.topics.TopicsSource"


def require_absent(parser, names):
    for name in names:
        if find_spec(name) is not None:
            parser.error(f"{name} remains importable; create a fresh excluded profile")
        try:
            importlib.metadata.distribution(name.replace("_", "-"))
        except importlib.metadata.PackageNotFoundError:
            pass
        else:
            parser.error(f"{name} distribution remains installed")


def check_plots_metadata():
    """Exercise the real wheel and editable metadata outside the inventory tree."""
    source = Path(__file__).resolve().parents[1] / "contribs/game_systems/evennia_plots"
    installed = importlib.metadata.distribution("evennia-plots")
    expected = {"evennia>=6.0", "evennia-links>=0.8.19"}

    def dependencies(requirements):
        return {item for item in requirements if ";" not in item}

    if dependencies(installed.requires or ()) != expected:
        raise ValueError("Installed Plots dependencies differ from the minimal profile")
    with tempfile.TemporaryDirectory(prefix="plots-wheel-") as temporary:
        scratch = Path(temporary)
        copy = scratch / "source"
        shutil.copytree(source, copy, ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
        uv = shutil.which("uv")
        command = (
            [uv, "build", "--wheel", "--out-dir", str(scratch), str(copy)]
            if uv
            else [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(scratch), str(copy)]
        )
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
        (wheel,) = scratch.glob("evennia_plots-*.whl")
        with ZipFile(wheel) as contents:
            (meta,) = [name for name in contents.namelist() if name.endswith(".dist-info/METADATA")]
            built = message_from_bytes(contents.read(meta))
            if dependencies(built.get_all("Requires-Dist", [])) != expected:
                raise ValueError("Plots wheel dependencies differ from the minimal profile")
            if "evennia_plots/integrations/notices.py" not in contents.namelist():
                raise ValueError("Plots wheel is missing its notice source")


def main(argv=None):
    """Configure only a disposable game and require a positive test count."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_dir", type=Path)
    parser.add_argument("--absent", action="append", default=[])
    parser.add_argument("--plot-backlink-render", action="store_true")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--legacy-plot-partner", choices=MIXED_VERSIONS)
    selection.add_argument(
        "--coverage",
        choices=("broad", "focused", "breadth"),
        default="broad",
        help="suite for full-host partner profiles",
    )
    selection.add_argument("--topics-profile", choices=TOPICS_PROFILES)
    selection.add_argument("--topics-row-locks", action="store_true")
    selection.add_argument("--minimal", action="store_true")
    selection.add_argument("--minimal-boards", action="store_true")
    selection.add_argument("--minimal-calendar", action="store_true")
    selection.add_argument("--minimal-lore", action="store_true")
    selection.add_argument("--minimal-moderation", action="store_true")
    selection.add_argument("--minimal-social", action="store_true")
    selection.add_argument("--minimal-plots", action="store_true")
    selection.add_argument("--minimal-xp", action="store_true")
    args = parser.parse_args(argv)
    if args.plot_backlink_render and "evennia_plots" not in args.absent:
        parser.error("--plot-backlink-render requires a physically absent Plots profile")
    if args.minimal_xp:
        args.absent = sorted(
            set(args.absent) | {"evennia_links", "evennia_notices", "evennia_accessibility"}
        )
    require_absent(parser, args.absent)
    if args.topics_profile:
        providers, test = TOPICS_PROFILES[args.topics_profile]
        visible = {f"evennia_{provider}" for provider in providers}
        all_providers = {f"evennia_{app}" for apps, _ in TOPICS_PROFILES.values() for app in apps}
        require_absent(parser, all_providers - visible)
        for name in visible | {"evennia_links", "evennia_notices"}:
            if find_spec(name) is None:
                parser.error(f"Topics profile requires {name}")
    game = args.game_dir.resolve()
    settings = game / "server/conf/settings.py"
    if not settings.is_file():
        parser.error("Supply an initialized disposable game")
    if args.coverage == "breadth":
        required = {
            "evennia_links",
            "evennia_notices",
            "evennia_lore",
            "evennia_calendar",
            "evennia_moderation",
        }
        missing = required - {name for name in required if find_spec(name) is not None}
        if missing:
            parser.error(
                "--coverage breadth requires the full-host partners: " + ", ".join(sorted(missing))
            )
    if args.topics_row_locks:
        return run_topics_row_locks(game)
    if args.minimal_xp:
        (game / "server/conf/notices_test_settings.py").write_text(
            "from server.conf.settings import *\n"
            + "\nif 'evennia_xp' not in INSTALLED_APPS: INSTALLED_APPS += ['evennia_xp']\n"
            + f"XP_ABSENT_PARTNERS = {args.absent!r}\n"
            + "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
        )
        return run_suite(game, ["evennia_xp.test_notice_standalone"])
    shutil.copyfile(
        Path(__file__).with_name("ci_notices_partner_tests.py"),
        game / "ci_notices_partner_tests.py",
    )
    extras = ""
    if args.topics_profile:
        required = sorted(visible | {"evennia_links", "evennia_notices"})
        extras = (
            f"INSTALLED_APPS = list(dict.fromkeys(INSTALLED_APPS + {required!r}))\n"
            f"assert {{app for app in INSTALLED_APPS if app in {sorted(all_providers)!r}}} "
            f"== set({sorted(visible)!r})\n"
            + (
                "BOARDS_CALENDAR_APP_LABEL = 'evennia_calendar'\n"
                if args.topics_profile == "calendar-boards"
                else ""
            )
        )
    elif args.minimal:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_notices']\n"
    elif args.minimal_boards:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_boards']\n"
    elif args.minimal_calendar:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_calendar']\n"
    elif args.minimal_lore:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_lore']\n"
    elif args.minimal_moderation:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_jobs', 'evennia_moderation']\n"
    elif args.minimal_social:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_posing', 'evennia_social']\n"
    elif args.minimal_plots:
        extras = "\nINSTALLED_APPS += ['evennia_links', 'evennia_plots']\n"
        check_plots_metadata()
    sources = {"fixture": "ci_notices_partner_tests.FixtureSource"}
    if find_spec("evennia_notices") is not None:
        sources["topics"] = TOPICS_SOURCE
    if find_spec("evennia_boards") is not None:
        sources["boards"] = "evennia_boards.integrations.notices.BoardNoticeSource"
    if find_spec("evennia_calendar") is not None:
        sources["calendar"] = "evennia_calendar.integrations.notices.CalendarNoticeSource"
    if find_spec("evennia_lore") is not None:
        sources["lore"] = "evennia_lore.integrations.notices.LoreNoticeSource"
    if find_spec("evennia_moderation") is not None:
        sources["moderation"] = "evennia_moderation.integrations.notices.ModerationNoticeSource"
    if find_spec("evennia_social") is not None:
        sources["social-pages"] = "evennia_social.integrations.notices.SocialPageNoticeSource"
    if find_spec("evennia_plots") is not None:
        sources["plots"] = "evennia_plots.integrations.notices.PlotNoticeSource"
    if find_spec("evennia_xp") is not None:
        sources["xp"] = "evennia_xp.integrations.notices.XPNoticeSource"
    if find_spec("evennia_rp_resources") is not None:
        sources["resources"] = "evennia_rp_resources.integrations.notices.ResourcesNoticeSource"
    if find_spec("evennia_economy") is not None:
        sources["economy"] = "evennia_economy.integrations.notices.EconomyNoticeSource"
    (game / "server/conf/notices_test_settings.py").write_text(
        "from server.conf.settings import *\n"
        + extras
        + f"NOTICES_ABSENT_PARTNERS = {args.absent!r}\n"
        + LINKS_TEST_RUNNER
        + "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
        + f"LINKS_NOTICE_SOURCES = {sources!r}\n"
    )
    if args.coverage == "breadth":
        return run_suite(game, ["evennia_lore", "evennia_calendar", "evennia_moderation"])
    if args.topics_profile:
        labels = [f"{TOPICS_TEST}.{test}"]
        labels.extend(
            f"{TOPICS_TEST}.{test}"
            for test in TOPICS_BOARD_OCCURRENCE_TESTS.get(args.topics_profile, ())
        )
        if args.topics_profile == "plots":
            labels.append(
                "evennia_notices.tests.test_following.FollowingPartialTests.test_plots_without_boards"
            )
        elif args.topics_profile == "calendar-boards":
            labels.append(
                "evennia_notices.tests.test_following.FollowingPartialTests.test_boards_without_plots"
            )
        return run_suite(game, labels, reject_skips=True)
    if args.minimal and all(
        find_spec(f"evennia_{name}") is None for name in ("calendar", "lore", "plots")
    ):
        check = run_suite(
            game,
            [
                "evennia_notices.tests.test_topics.TopicFollowTests.test_no_provider_command_and_preference"
            ],
            reject_skips=True,
        )
        if check:
            return check
    if args.legacy_plot_partner:
        if (
            game.name != "game"
            or not game.parent.name.startswith("ci-profile-")
            or Path(sys.prefix).resolve() != game.parent / "venv"
        ):
            parser.error("--legacy-plot-partner requires a fresh ci_profile.py environment")
        return run_mixed(game, args.legacy_plot_partner)
    if (
        all(
            find_spec(app) is not None
            for app in (
                "evennia_notices",
                "evennia_lore",
                "evennia_plots",
                "evennia_scenes",
                "evennia_calendar",
                "evennia_boards",
                "evennia_social",
            )
        )
        and args.coverage != "breadth"
    ):
        race = run_suite(game, ["evennia_notices.tests.test_topic_concurrency"], reject_skips=True)
        if race:
            return race
    focused = args.coverage == "focused"
    labels = ["ci_notices_partner_tests", "evennia_links.test_notices"]
    if args.plot_backlink_render:
        if find_spec("evennia_scenes") is None:
            parser.error("--plot-backlink-render requires Scenes")
        labels.append(ABSENT_PLOTS_RENDER_LABEL)
    if find_spec("evennia_notices") is not None:
        labels.append("evennia_notices")
    if find_spec("evennia_moderation") is not None:
        labels.extend(FOCUSED_LABELS["evennia_moderation"] if focused else ["evennia_moderation"])
    if find_spec("evennia_boards") is not None:
        if find_spec("evennia_notices") is None:
            labels.append("evennia_boards.test_notice_adapter.StandaloneActivityTests")
        else:
            labels.extend(
                ["evennia_boards.test_notice_adapter", "evennia_boards.test_notice_concurrency"]
            )
    if find_spec("evennia_lore") is not None:
        if args.minimal_lore:
            labels.append("evennia_lore.test_notice_adapter")
        else:
            labels.extend(FOCUSED_LABELS["evennia_lore"] if focused else ["evennia_lore"])
    if find_spec("evennia_calendar") is not None:
        if args.minimal_calendar:
            labels.extend(
                ["evennia_calendar.test_notice_adapter", "evennia_calendar.test_notice_repairs"]
            )
        else:
            labels.extend(FOCUSED_LABELS["evennia_calendar"] if focused else ["evennia_calendar"])
    if find_spec("evennia_social") is not None:
        labels.extend(
            [
                "evennia_social.tests.test_notice_ignores",
                "evennia_social.tests.test_notice_ownership",
            ]
        )
        if find_spec("evennia_notices") is None:
            labels.append("evennia_social.tests.test_page_notices.StandalonePageTests")
        else:
            labels.extend(
                [
                    "evennia_social.tests.test_page_notices",
                    "evennia_social.tests.test_page_notice_concurrency",
                ]
            )
    if find_spec("evennia_plots") is not None:
        if find_spec("evennia_notices") is None:
            labels.extend(
                [
                    "evennia_plots.test_notice_adapter.StandalonePlotNoticeTests",
                    "evennia_plots.test_quiet.QuietWithoutPartnersTests",
                ]
            )
        else:
            labels.extend(
                ["evennia_plots.test_notice_adapter", "evennia_plots.test_notice_concurrency"]
            )
    if find_spec("evennia_rp_resources") is not None:
        labels.extend(
            ["evennia_rp_resources.test_notices", "evennia_rp_resources.test_notice_concurrency"]
        )
    if find_spec("evennia_economy") is not None:
        labels.extend(["evennia_economy.test_notices", "evennia_economy.test_notice_concurrency"])
    if find_spec("evennia_xp") is not None:
        labels.append("evennia_xp.test_notice_standalone")
        if find_spec("evennia_notices") is not None:
            labels.extend(["evennia_xp.test_notice_inbox", "evennia_xp.test_notice_concurrency"])
    return run_suite(game, labels)


def _mixed_phase(game, partner, version, label, *, migrate):
    env = dict(
        os.environ,
        DJANGO_SETTINGS_MODULE="server.conf.notices_test_settings",
        ECS_PLOT_MIXED_PARTNER=partner,
        ECS_PLOT_MIXED_VERSION=version,
        ECS_PLOT_MIXED_MIGRATE="1" if migrate else "0",
    )
    worker = (
        "import django, evennia, os, unittest; django.setup(); evennia._init(); "
        "from django.core.management import call_command; "
        "os.environ['ECS_PLOT_MIXED_MIGRATE'] == '1' and "
        "call_command('migrate', interactive=False, verbosity=0); "
        "unittest.main(module=None)"
    )
    qualified = f"ci_notices_partner_tests.PlotFollowMixedReaderTests.{label}"
    print(f"{partner} {version}: {qualified}", flush=True)
    result = subprocess.run(
        [sys.executable, "-c", worker, qualified],
        cwd=game,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return test_exit_code(result)


def _install_base_partner(partner):
    root = Path(__file__).resolve().parents[1]
    package = f"contribs/game_systems/evennia_{partner}"
    archive = subprocess.check_output(
        ["git", "archive", "--format=tar", MIXED_BASE, package],
        cwd=root,
    )
    with tempfile.TemporaryDirectory(prefix=f"plots-mixed-{partner}-") as temporary:
        with tarfile.open(fileobj=io.BytesIO(archive)) as content:
            content.extractall(temporary, filter="data")
        subprocess.run(
            [
                *pip_install_command(),
                "--no-deps",
                "--force-reinstall",
                str(Path(temporary) / package),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )


def run_mixed(game, partner):
    """Use fresh Python processes on each side of the installed package change."""
    shutil.copyfile(
        Path(__file__).with_name("ci_plot_follow_mixed_tests.py"),
        game / "ci_plot_follow_mixed_tests.py",
    )
    old, new = MIXED_VERSIONS[partner]
    if partner in {"scenes", "lore"}:
        code = _mixed_phase(game, partner, new, f"test_seed_{partner}", migrate=True)
        if code:
            return code
    _install_base_partner(partner)
    label = {
        "scenes": "test_base_scenes_omits_restricted_backlink",
        "lore": "test_base_lore_omits_restricted_backlink_and_weight",
        "plots": "test_base_plots_with_new_scenes_and_lore",
        "notices": "test_base_inbox_routes_legacy_plots_and_holds_follows",
    }[partner]
    return _mixed_phase(game, partner, old, label, migrate=partner in {"plots", "notices"})


def run_topics_row_locks(game):
    """Run compound Boards discovery against the disposable CI PostgreSQL service."""
    subprocess.run(
        [*pip_install_command(), "psycopg[binary]>=3.2,<4"],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    (game / "server/conf/notices_test_settings.py").write_text(
        "from os import environ\n"
        "from server.conf.settings import *\n"
        "INSTALLED_APPS += ['evennia_links', 'evennia_boards', 'evennia_plots', 'evennia_notices']\n"
        "DATABASES = {'default': {\n"
        "    'ENGINE': 'django.db.backends.postgresql',\n"
        "    'HOST': '127.0.0.1', 'PORT': environ['TOPICS_POSTGRES_PORT'],\n"
        "    'NAME': 'topics_ci', 'USER': 'topics_ci',\n"
        "    'PASSWORD': environ['TOPICS_POSTGRES_PASSWORD'],\n"
        "}}\n"
        "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n" + LINKS_TEST_RUNNER
    )
    # Bootstrap ServerConfig before Evennia can initialize. The test launcher
    # runs the system checks after Evennia loads the default command sets.
    subprocess.run(
        [
            sys.executable,
            "-m",
            "django",
            "migrate",
            "--settings=server.conf.notices_test_settings",
            "--noinput",
            "--verbosity=0",
            "--skip-checks",
        ],
        cwd=game,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return run_suite(
        game,
        [
            "evennia_boards.test_notice_concurrency.BoardsRowLockTests",
            f"{TOPICS_TEST}.test_topics_winner_transfers_an_unattempted_board_summary_for_linked_post",
        ],
        reject_skips=True,
    )


def run_suite(game, labels, *, reject_skips=False):
    print(f"Test labels: {', '.join(labels)}", flush=True)
    result = subprocess.run(
        [shutil.which("evennia"), "test", "--settings=notices_test_settings.py", *labels],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    code = test_exit_code(result)
    if reject_skips and re.search(r"skipped=[1-9]", result.stdout):
        return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
