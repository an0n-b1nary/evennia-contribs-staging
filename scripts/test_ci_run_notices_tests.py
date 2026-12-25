# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Profile harness rejects false absence and preserves positive-count checking."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ci_run_notices_tests as runner


class NoticeRunnerTests(unittest.TestCase):
    """No optional profile may quietly retain the allegedly absent distribution."""

    def test_social_topics_profile_runs_the_finger_action_case(self):
        self.assertEqual(
            runner.TOPICS_PROFILES["social"],
            (
                ("lore", "social", "posing"),
                "test_social_profile_theme_offers_private_topic_follow_action",
            ),
        )

    def test_following_absence_labels_stay_inline_in_topics_profiles(self):
        selections = (
            (
                "plots",
                "evennia_notices.tests.test_following.FollowingPartialTests.test_plots_without_boards",
            ),
            (
                "calendar-boards",
                "evennia_notices.tests.test_following.FollowingPartialTests.test_boards_without_plots",
            ),
        )
        for profile, partial_label in selections:
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
                game = Path(temporary)
                (game / "server/conf").mkdir(parents=True)
                (game / "server/conf/settings.py").write_text("")
                providers, test = runner.TOPICS_PROFILES[profile]
                available = {f"evennia_{name}" for name in providers} | {
                    "evennia_links",
                    "evennia_notices",
                }
                with (
                    patch.object(
                        runner,
                        "find_spec",
                        side_effect=lambda name, available=available: (
                            object() if name in available else None
                        ),
                    ),
                    patch.object(
                        runner.importlib.metadata,
                        "distribution",
                        side_effect=runner.importlib.metadata.PackageNotFoundError,
                    ),
                    patch.object(runner, "run_suite", return_value=0) as run,
                ):
                    self.assertEqual(runner.main([str(game), "--topics-profile", profile]), 0)
                self.assertEqual(
                    run.call_args.args[1],
                    [
                        f"{runner.TOPICS_TEST}.{test}",
                        *(
                            f"{runner.TOPICS_TEST}.{name}"
                            for name in runner.TOPICS_BOARD_OCCURRENCE_TESTS.get(profile, ())
                        ),
                        partial_label,
                    ],
                )
                self.assertTrue(run.call_args.kwargs["reject_skips"])

    def test_board_occurrence_profiles_run_real_provider_arbitration_without_skips(self):
        selections = {
            "calendar-boards": [
                "test_calendar_boards_direct_link_and_post_archive",
                "test_calendar_linked_post_transfers_board_summary_to_scoped_topic",
                "test_old_boards_capability_uses_exact_legacy_topic_projection",
                "test_scoped_topic_read_restoration_settles_unsubscribed_board_post",
                "test_shared_topic_group_hints_only_the_eligible_exact_session_once",
                "test_pruned_board_winner_keeps_unbound_topic_path_until_reversal",
                "test_multi_character_topic_winner_without_board_subscription_stays_deterministic",
                "test_failed_fresh_topic_cohort_marks_only_its_fresh_outbox",
                "test_settled_transferred_board_duplicate_does_not_hold_a_new_slot",
            ],
            "plots-boards": [
                "test_plots_board_direct_link",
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
            ],
        }
        for profile, expected in selections.items():
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
                game = Path(temporary)
                (game / "server/conf").mkdir(parents=True)
                (game / "server/conf/settings.py").write_text("")
                providers, _ = runner.TOPICS_PROFILES[profile]
                available = {f"evennia_{name}" for name in providers} | {
                    "evennia_links",
                    "evennia_notices",
                    "evennia_boards",
                }
                with (
                    patch.object(
                        runner,
                        "find_spec",
                        side_effect=lambda name, available=available: (
                            object() if name in available else None
                        ),
                    ),
                    patch.object(
                        runner.importlib.metadata,
                        "distribution",
                        side_effect=runner.importlib.metadata.PackageNotFoundError,
                    ),
                    patch.object(runner, "run_suite", return_value=0) as run,
                ):
                    self.assertEqual(runner.main([str(game), "--topics-profile", profile]), 0)
                labels = run.call_args.args[1]
                expected_labels = [f"{runner.TOPICS_TEST}.{name}" for name in expected]
                if profile == "calendar-boards":
                    expected_labels.append(
                        "evennia_notices.tests.test_following.FollowingPartialTests.test_boards_without_plots"
                    )
                self.assertEqual(labels, expected_labels)
                self.assertTrue(run.call_args.kwargs["reject_skips"])

    def test_topics_row_lock_profile_migrates_before_starting_evennia(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            completed = Mock(returncode=0, stdout="Ran 1 test\nOK")
            with (
                patch.object(runner, "pip_install_command", return_value=["uv", "pip", "install"]),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed) as run,
            ):
                self.assertEqual(runner.run_topics_row_locks(game), 0)
            install, migrate, test = [call.args[0] for call in run.call_args_list]
            self.assertIn("psycopg[binary]>=3.2,<4", install)
            self.assertEqual(migrate[1:4], ["-m", "django", "migrate"])
            self.assertIn("--settings=server.conf.notices_test_settings", migrate)
            self.assertIn("--skip-checks", migrate)
            self.assertEqual(test[:2], ["evennia", "test"])
            self.assertIn("evennia_boards.test_notice_concurrency.BoardsRowLockTests", test)
            self.assertIn(
                f"{runner.TOPICS_TEST}.test_topics_winner_transfers_an_unattempted_board_summary_for_linked_post",
                test,
            )

    def test_importable_absent_package_is_rejected_before_running(self):
        with (
            patch.object(runner, "find_spec", return_value=object()),
            self.assertRaises(SystemExit),
        ):
            runner.main(["unused", "--absent", "evennia_social"])

    def test_installed_distribution_without_import_is_rejected(self):
        with (
            patch.object(runner, "find_spec", return_value=None),
            patch.object(runner.importlib.metadata, "distribution", return_value=object()),
            self.assertRaises(SystemExit),
        ):
            runner.main(["unused", "--absent", "evennia_social"])

    def test_minimal_settings_and_positive_count_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            completed = Mock(returncode=0, stdout="Ran 0 tests\nOK")
            with (
                patch.object(runner, "find_spec", return_value=object()),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed),
            ):
                self.assertNotEqual(runner.main([str(game), "--minimal"]), 0)
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            self.assertIn("evennia_notices", settings)
            self.assertIn("MD5PasswordHasher", settings)
            namespace = {"INSTALLED_APPS": []}
            exec(settings.partition("\n")[2], namespace)
            self.assertEqual(namespace["TEST_RUNNER"], "evennia_links.testing.TestRunner")

    def test_minimal_calendar_settings_use_actual_source_and_no_inbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            completed = Mock(returncode=0, stdout="Ran 12 tests\nOK")
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: (
                        object() if name in {"evennia_calendar", "evennia_links"} else None
                    ),
                ),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-calendar"]), 0)
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            namespace = {"INSTALLED_APPS": []}
            exec(settings.partition("\n")[2], namespace)
            self.assertIn("evennia_calendar", namespace["INSTALLED_APPS"])
            self.assertNotIn("evennia_notices", namespace["INSTALLED_APPS"])
            self.assertIn("calendar", namespace["LINKS_NOTICE_SOURCES"])
            self.assertIn("evennia_calendar.test_notice_adapter", run.call_args.args[0])
            self.assertIn("evennia_calendar.test_notice_repairs", run.call_args.args[0])

    def test_calendar_suite_runs_when_inbox_is_present(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            completed = Mock(returncode=0, stdout="Ran 12 tests\nOK")
            with (
                patch.object(runner, "find_spec", return_value=object()),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed) as run,
            ):
                self.assertEqual(runner.main([str(game)]), 0)
            self.assertIn("evennia_calendar", run.call_args.args[0])
            self.assertIn("evennia_notices", run.call_args.args[0])
            self.assertIn("evennia_lore", run.call_args.args[0])

    def test_focused_profiles_keep_notice_checks_with_real_partner_combinations(self):
        for absent in (None, "evennia_notices", "evennia_social"):
            with self.subTest(absent=absent), tempfile.TemporaryDirectory() as temporary:
                game = Path(temporary)
                (game / "server/conf").mkdir(parents=True)
                (game / "server/conf/settings.py").write_text("")
                absent_args = ["--absent", absent] if absent else []
                with (
                    patch.object(
                        runner,
                        "find_spec",
                        side_effect=lambda name, absent=absent: (
                            None if name == absent else object()
                        ),
                    ),
                    patch.object(
                        runner.importlib.metadata,
                        "distribution",
                        side_effect=runner.importlib.metadata.PackageNotFoundError,
                    ),
                    patch.object(runner, "run_suite", return_value=0) as run,
                ):
                    self.assertEqual(
                        runner.main([str(game), "--coverage", "focused", *absent_args]), 0
                    )
                labels = run.call_args.args[1]
                self.assertIn("ci_notices_partner_tests", labels)
                self.assertIn("evennia_calendar.tests.TestNotices", labels)
                self.assertIn("evennia_calendar.test_notice_concurrency", labels)
                self.assertIn("evennia_lore.test_layers.TestAffirmation", labels)
                self.assertIn("evennia_lore.test_notice_concurrency", labels)
                self.assertIn("evennia_moderation.test_notice_privacy", labels)
                self.assertIn("evennia_moderation.test_notice_concurrency", labels)
                self.assertNotIn("evennia_calendar", labels)
                self.assertNotIn("evennia_lore", labels)
                self.assertNotIn("evennia_moderation", labels)
                self.assertEqual("evennia_notices" in labels, absent != "evennia_notices")
                social_labels = [label for label in labels if label.startswith("evennia_social.")]
                if absent == "evennia_social":
                    self.assertFalse(social_labels)
                elif absent == "evennia_notices":
                    self.assertIn(
                        "evennia_social.tests.test_page_notices.StandalonePageTests", social_labels
                    )
                else:
                    self.assertIn(
                        "evennia_social.tests.test_page_notice_concurrency", social_labels
                    )

    def test_breadth_coverage_runs_only_full_host_lore_calendar_moderation(self):
        full_host = {
            "evennia_links",
            "evennia_notices",
            "evennia_lore",
            "evennia_calendar",
            "evennia_moderation",
            "evennia_boards",
            "evennia_plots",
            "evennia_scenes",
            "evennia_social",
        }
        for absent in (None, "evennia_social"):
            with self.subTest(absent=absent), tempfile.TemporaryDirectory() as temporary:
                game = Path(temporary)
                (game / "server/conf").mkdir(parents=True)
                (game / "server/conf/settings.py").write_text("")
                available = full_host - ({absent} if absent else set())
                args = [str(game), "--coverage", "breadth"]
                if absent:
                    args.extend(("--absent", absent))
                with (
                    patch.object(
                        runner,
                        "find_spec",
                        side_effect=lambda name, available=available: (
                            object() if name in available else None
                        ),
                    ),
                    patch.object(
                        runner.importlib.metadata,
                        "distribution",
                        side_effect=runner.importlib.metadata.PackageNotFoundError,
                    ),
                    patch.object(runner, "run_suite", return_value=0) as run,
                ):
                    self.assertEqual(runner.main(args), 0)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(
                    run.call_args.args[1],
                    ["evennia_lore", "evennia_calendar", "evennia_moderation"],
                )
                settings = (game / "server/conf/notices_test_settings.py").read_text()
                self.assertIn(
                    "evennia_calendar.integrations.notices.CalendarNoticeSource", settings
                )
                self.assertIn("evennia_lore.integrations.notices.LoreNoticeSource", settings)
                self.assertIn(
                    "evennia_moderation.integrations.notices.ModerationNoticeSource", settings
                )
                self.assertEqual("social-pages" in settings, absent is None)
                if absent:
                    self.assertIn("'evennia_social'", settings)

    def test_breadth_coverage_rejects_incomplete_host_without_running_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            available = {
                "evennia_links",
                "evennia_notices",
                "evennia_calendar",
                "evennia_moderation",
            }
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: object() if name in available else None,
                ),
                patch.object(runner, "run_suite") as run,
                self.assertRaises(SystemExit),
            ):
                runner.main([str(game), "--coverage", "breadth"])
            run.assert_not_called()

    def test_minimal_lore_collects_only_core_without_web_partners(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            completed = Mock(returncode=0, stdout="Ran 12 tests\nOK")
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: (
                        object() if name in {"evennia_lore", "evennia_links"} else None
                    ),
                ),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-lore"]), 0)
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            self.assertIn("evennia_lore.integrations.notices.LoreNoticeSource", settings)
            self.assertIn("evennia_lore.test_notice_adapter", run.call_args.args[0])
            self.assertNotIn("evennia_lore", run.call_args.args[0])

    def test_moderation_suite_runs_with_inbox_and_minimal_independent_settings(self):
        for minimal in (False, True):
            with self.subTest(minimal=minimal), tempfile.TemporaryDirectory() as temporary:
                game = Path(temporary)
                (game / "server/conf").mkdir(parents=True)
                (game / "server/conf/settings.py").write_text("")
                installed = {"evennia_links", "evennia_jobs", "evennia_moderation"}
                if not minimal:
                    installed.add("evennia_notices")
                with (
                    patch.object(
                        runner,
                        "find_spec",
                        side_effect=lambda name, installed=installed: (
                            object() if name in installed else None
                        ),
                    ),
                    patch.object(runner.shutil, "which", return_value="evennia"),
                    patch.object(
                        runner.subprocess,
                        "run",
                        return_value=Mock(returncode=0, stdout="Ran 12 tests\nOK"),
                    ) as run,
                ):
                    self.assertEqual(
                        runner.main([str(game), *(["--minimal-moderation"] if minimal else [])]), 0
                    )
                self.assertIn("evennia_moderation", run.call_args.args[0])
                content = (game / "server/conf/notices_test_settings.py").read_text()
                self.assertIn("ModerationNoticeSource", content)
                if minimal:
                    namespace = {"INSTALLED_APPS": []}
                    exec(content.partition("\n")[2], namespace)
                    self.assertEqual(
                        namespace["INSTALLED_APPS"],
                        ["evennia_links", "evennia_jobs", "evennia_moderation"],
                    )

    def test_minimal_boards_collects_only_standalone_core_without_web_partners(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: (
                        object() if name in {"evennia_boards", "evennia_links"} else None
                    ),
                ),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(
                    runner.subprocess,
                    "run",
                    return_value=Mock(returncode=0, stdout="Ran 12 tests\nOK"),
                ) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-boards"]), 0)
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            namespace = {"INSTALLED_APPS": []}
            exec(settings.partition("\n")[2], namespace)
            self.assertEqual(namespace["INSTALLED_APPS"], ["evennia_links", "evennia_boards"])
            self.assertIn("BoardNoticeSource", namespace["LINKS_NOTICE_SOURCES"]["boards"])
            self.assertIn(
                "evennia_boards.test_notice_adapter.StandaloneActivityTests", run.call_args.args[0]
            )

    def test_minimal_social_uses_standalone_tests_without_inbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: (
                        object()
                        if name in {"evennia_links", "evennia_posing", "evennia_social"}
                        else None
                    ),
                ),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(
                    runner.subprocess,
                    "run",
                    return_value=Mock(returncode=0, stdout="Ran 12 tests\nOK"),
                ) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-social"]), 0)
            namespace = {"INSTALLED_APPS": []}
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            exec(settings.partition("\n")[2], namespace)
            self.assertEqual(
                namespace["INSTALLED_APPS"], ["evennia_links", "evennia_posing", "evennia_social"]
            )
            self.assertIn("social-pages", namespace["LINKS_NOTICE_SOURCES"])
            self.assertIn(
                "evennia_social.tests.test_page_notices.StandalonePageTests", run.call_args.args[0]
            )
            self.assertNotIn(
                "evennia_social.tests.test_page_notice_concurrency", run.call_args.args[0]
            )

    def test_minimal_plots_verifies_package_and_collects_standalone_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: (
                        object() if name in {"evennia_links", "evennia_plots"} else None
                    ),
                ),
                patch.object(runner, "check_plots_metadata") as package_check,
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(
                    runner.subprocess,
                    "run",
                    return_value=Mock(returncode=0, stdout="Ran 7 tests\nOK"),
                ) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-plots"]), 0)
            package_check.assert_called_once_with()
            namespace = {"INSTALLED_APPS": []}
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            exec(settings.partition("\n")[2], namespace)
            self.assertEqual(namespace["INSTALLED_APPS"], ["evennia_links", "evennia_plots"])
            self.assertIn("PlotNoticeSource", namespace["LINKS_NOTICE_SOURCES"]["plots"])
            self.assertIn(
                "evennia_plots.test_notice_adapter.StandalonePlotNoticeTests", run.call_args.args[0]
            )
            self.assertIn(
                "evennia_plots.test_quiet.QuietWithoutPartnersTests", run.call_args.args[0]
            )
            self.assertNotIn("evennia_plots.test_notice_concurrency", run.call_args.args[0])


class XPNoticeRunnerTests(unittest.TestCase):
    def test_core_xp_runs_without_links_fixture_or_runner(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("")
            completed = Mock(returncode=0, stdout="Ran 9 tests\nOK")
            with (
                patch.object(runner, "find_spec", return_value=None),
                patch.object(
                    runner.importlib.metadata,
                    "distribution",
                    side_effect=runner.importlib.metadata.PackageNotFoundError,
                ),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run", return_value=completed) as run,
            ):
                self.assertEqual(runner.main([str(game), "--minimal-xp"]), 0)
            self.assertEqual(run.call_args.args[0][-1], "evennia_xp.test_notice_standalone")
            settings = (game / "server/conf/notices_test_settings.py").read_text()
            namespace = {"INSTALLED_APPS": []}
            exec(settings.partition("\n")[2], namespace)
            self.assertEqual(namespace["INSTALLED_APPS"], ["evennia_xp"])
            self.assertNotIn("TEST_RUNNER", namespace)
            self.assertEqual(
                set(namespace["XP_ABSENT_PARTNERS"]),
                {"evennia_links", "evennia_notices", "evennia_accessibility"},
            )


class PlotFollowProfileTests(unittest.TestCase):
    def game(self, root):
        game = Path(root) / "game"
        (game / "server/conf").mkdir(parents=True)
        (game / "server/conf/settings.py").write_text("")
        return game

    def test_no_plots_render_label_is_added_only_for_the_absent_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = self.game(temporary)
            with (
                patch.object(
                    runner,
                    "find_spec",
                    side_effect=lambda name: None if name == "evennia_plots" else object(),
                ),
                patch.object(
                    runner.importlib.metadata,
                    "distribution",
                    side_effect=runner.importlib.metadata.PackageNotFoundError,
                ),
                patch.object(runner, "run_suite", return_value=0) as suite,
            ):
                self.assertEqual(
                    runner.main(
                        [
                            str(game),
                            "--coverage",
                            "focused",
                            "--absent",
                            "evennia_plots",
                            "--plot-backlink-render",
                        ]
                    ),
                    0,
                )
                self.assertIn(runner.ABSENT_PLOTS_RENDER_LABEL, suite.call_args.args[1])
                self.assertIn("evennia_lore.test_notice_adapter", suite.call_args.args[1])
            with self.assertRaises(SystemExit):
                runner.main([str(game), "--plot-backlink-render"])

    def test_mixed_cli_replaces_only_inside_the_disposable_profile(self):
        with tempfile.TemporaryDirectory(prefix="ci-profile-") as temporary:
            game = self.game(temporary)
            with (
                patch.object(runner, "find_spec", return_value=object()),
                patch.object(runner, "run_mixed", return_value=0) as mixed,
                patch.object(runner.sys, "prefix", str(game.parent / "venv")),
            ):
                for partner in runner.MIXED_VERSIONS:
                    self.assertEqual(runner.main([str(game), "--legacy-plot-partner", partner]), 0)
                    mixed.assert_called_with(game, partner)

    def test_reader_seed_and_verify_use_distinct_processes_and_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = self.game(temporary)
            calls = Mock()
            calls.install.return_value = None
            calls.run.return_value = Mock(returncode=0, stdout="Ran 1 test\nOK")
            with (
                patch.object(runner, "_install_base_partner", calls.install),
                patch.object(runner.subprocess, "run", calls.run),
            ):
                self.assertEqual(runner.run_mixed(game, "scenes"), 0)
            seed, install, verify = calls.mock_calls
            self.assertEqual([seed[0], install[0], verify[0]], ["run", "install", "run"])
            self.assertEqual(seed.kwargs["env"]["ECS_PLOT_MIXED_VERSION"], "0.8.6")
            self.assertEqual(verify.kwargs["env"]["ECS_PLOT_MIXED_VERSION"], "0.8.4")
            self.assertEqual(seed.kwargs["env"]["ECS_PLOT_MIXED_MIGRATE"], "1")
            self.assertEqual(verify.kwargs["env"]["ECS_PLOT_MIXED_MIGRATE"], "0")
            self.assertTrue(seed.args[0][-1].endswith(".test_seed_scenes"))
            self.assertTrue(
                verify.args[0][-1].endswith(".test_base_scenes_omits_restricted_backlink")
            )
            self.assertEqual(seed.kwargs["cwd"], game)
            self.assertEqual(verify.kwargs["cwd"], game)
