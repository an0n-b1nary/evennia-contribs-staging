# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Ensure partner-test invocation never accepts a zero-test launcher exit."""

import ast
import contextlib
import io
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ci_run_partner_tests as runner


class TestPartnerRunner(unittest.TestCase):
    """Validate the real launcher's error and silently-green failure contracts."""

    def result_code(self, code, output):
        """Apply the runner check while keeping the unittest output concise."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return runner.test_exit_code(subprocess.CompletedProcess([], code, stdout=output))

    def test_zero_tests_or_import_failure_cannot_pass(self):
        """A successful process status requires an actual test-run summary."""
        for output in (
            "Ran 0 tests\nOK\n",
            "Settings import failed\n",
            "Found 0 test(s).\n",
            "Import failure: expected Ran 8 tests\n",
        ):
            with self.subTest(output=output):
                self.assertEqual(self.result_code(0, output), 1)

    def test_failed_test_exit_is_propagated(self):
        """Preserve the launcher failure status when tests fail."""
        self.assertEqual(self.result_code(2, "Ran 8 tests\nFAILED\n"), 2)

    def test_a_positive_count_passes_for_singular_and_plural(self):
        """Accept real unittest summaries for one or multiple tests."""
        for output in ("Ran 1 test in 0.2s\nOK\n", "Ran 278 tests in 30s\nOK\n"):
            with self.subTest(output=output):
                self.assertEqual(self.result_code(0, output), 0)

    def test_required_partner_method_must_pass_and_must_not_skip(self):
        import ci_run_rp_contest_tests as contest_runner

        required = (
            "ProfileContractTests.test_expected_optional_partners_match_registration_and_installation",
        )
        passed = (
            "test_expected_optional_partners_match_registration_and_installation "
            "(evennia_rp_contest.tests.test_integrations.ProfileContractTests."
            "test_expected_optional_partners_match_registration_and_installation) ... ok\n"
            "Ran 1 test in 0.1s\nOK\n"
        )
        skipped = passed.replace("... ok", "... skipped 'profile was absent'")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                contest_runner.required_method_exit_code(
                    subprocess.CompletedProcess([], 0, stdout=passed), required
                ),
                0,
            )
            self.assertEqual(
                contest_runner.required_method_exit_code(
                    subprocess.CompletedProcess([], 0, stdout=skipped), required
                ),
                1,
            )
            wrong_module = passed.replace("test_integrations", "test_services")
            self.assertEqual(
                contest_runner.required_method_exit_code(
                    subprocess.CompletedProcess([], 0, stdout=wrong_module), required
                ),
                1,
            )

    def test_contest_runner_rejects_wrong_physical_partner_presence(self):
        import ci_run_rp_contest_tests as contest_runner

        with tempfile.TemporaryDirectory() as directory:
            game = Path(directory)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("", encoding="utf-8")
            with (
                patch.object(
                    contest_runner,
                    "find_spec",
                    side_effect=lambda partner: object() if partner == "evennia_scenes" else None,
                ),
                patch.object(contest_runner.shutil, "which", return_value="evennia"),
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                contest_runner.main([str(game), "--absent", "evennia_scenes"])

    def race_code(self, code, output):
        """Apply the race-run check while keeping the unittest output concise."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return runner.race_exit_code(subprocess.CompletedProcess([], code, stdout=output))

    def test_race_runs_fail_when_a_race_skips_for_want_of_a_file_backed_database(self):
        skipped = (
            "test_x (m.C.test_x) ... skipped 'Needs a file-backed test database: "
            "SQLite in memory fails competing writers at once'\nRan 1 test\nOK (skipped=1)\n"
        )
        self.assertEqual(self.race_code(0, skipped), 1)
        self.assertEqual(self.result_code(0, skipped), 0)

    def test_race_runs_accept_partner_absence_skips(self):
        output = "test_x (m.C.test_x) ... skipped 'Economy absent'\nRan 1 test\nOK (skipped=1)\n"
        self.assertEqual(self.race_code(0, output), 0)

    def test_race_runs_still_need_a_positive_count_and_keep_failures(self):
        self.assertEqual(self.race_code(0, "Ran 0 tests\nOK\n"), 1)
        self.assertEqual(self.race_code(2, "Ran 8 tests\nFAILED\n"), 2)

    def test_file_backed_skip_marker_matches_the_links_skip_reason(self):
        """The guard's marker is part of the reason evennia_links gives, read without Django."""
        source = runner.REPO_ROOT / "contribs/base_systems/evennia_links/test_transactions.py"
        values = [
            node.value
            for node in ast.parse(source.read_text(encoding="utf-8")).body
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "FILE_BACKED_ONLY"
        ]
        self.assertEqual(len(values), 1)
        self.assertIsInstance(values[0], ast.Constant)
        self.assertIsInstance(values[0].value, str)
        self.assertIn(runner.FILE_BACKED_SKIP, values[0].value)

    def test_launch_uses_the_disposable_game_and_preserves_its_original_settings(self):
        """Keep generated settings intact and close stdin on the child test process."""
        with tempfile.TemporaryDirectory() as directory:
            game = Path(directory)
            conf = game / "server" / "conf"
            conf.mkdir(parents=True)
            original = "# Original generated game settings\n"
            (conf / "settings.py").write_text(original, encoding="utf-8")
            with (
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(
                    runner.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout="Ran 8 tests\nOK\n"),
                ) as launch,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(runner.main([str(game), "--calendar", "absent"]), 0)
            self.assertEqual((conf / "settings.py").read_text(encoding="utf-8"), original)
            self.assertIn(
                "PARTNER_TEST_CALENDAR = False",
                (conf / "partner_test_settings.py").read_text(encoding="utf-8"),
            )
            self.assertIn("--settings=partner_test_settings.py", launch.call_args.args[0])
            self.assertEqual(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(launch.call_args.kwargs["cwd"], game.resolve())
            self.assertEqual(
                (game / "web/templates/rest_framework/api.html").read_bytes(),
                (
                    runner.REPO_ROOT / "example_game/web/templates/rest_framework/api.html"
                ).read_bytes(),
            )

    def test_building_rejects_an_allegedly_absent_importable_partner(self):
        with (
            patch.object(runner, "find_spec", return_value=object()),
            self.assertRaisesRegex(ValueError, "still importable"),
        ):
            runner.building_profile(Path("unused"), ["evennia_maps"], "evennia")

    def test_the_calendar_run_rejects_an_allegedly_absent_importable_partner(self):
        with tempfile.TemporaryDirectory() as directory:
            game = Path(directory)
            (game / "server/conf").mkdir(parents=True)
            (game / "server/conf/settings.py").write_text("", encoding="utf-8")
            with (
                patch.object(runner, "find_spec", return_value=object()),
                patch.object(runner.shutil, "which", return_value="evennia"),
                patch.object(runner.subprocess, "run") as launch,
                self.assertRaisesRegex(ValueError, "evennia_plots is still importable"),
            ):
                runner.main([str(game), "--calendar", "present", "--absent", "evennia_plots"])
            launch.assert_not_called()

    def test_building_race_gate_cannot_pass_without_running_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            game = Path(directory)
            (game / "server/conf").mkdir(parents=True)
            with (
                patch.object(runner, "find_spec", return_value=None),
                patch.object(
                    runner.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, stdout="Ran 24 tests\nOK\n"),
                        subprocess.CompletedProcess([], 0, stdout="Settings import failed\n"),
                    ],
                ) as launch,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(runner.building_profile(game, ["evennia_jobs"], "evennia"), 1)
            self.assertEqual(launch.call_count, 2)
            race_command = launch.call_args.args[0]
            self.assertIn("--settings=building_race_settings.py", race_command)
            self.assertIn(runner.RACE_VERBOSITY, race_command)
            self.assertNotIn("evennia_jobs.test_concurrency", race_command)
            self.assertEqual(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertIn(
                "building-races.sqlite3",
                (game / "server/conf/building_race_settings.py").read_text(encoding="utf-8"),
            )


class TestRunnerHosts(unittest.TestCase):
    """Every host uses the links test runner, and long suites run in parallel."""

    def launch(self, module, argv, game, init=False, output=None, expected=0, stderr=None):
        """Run a runner's main() with `evennia` mocked; return its test commands.

        `init` lets a mocked `evennia --init` create the game the runner then
        configures; otherwise `game` is pre-initialized (or must not exist).
        `output` maps a test command to its stdout; `expected` is main()'s result;
        `stderr` collects what the runner prints there.
        """
        commands = []

        def run(command, **kwargs):
            if init and "--init" in command:
                (Path(command[-1]) / "server/conf").mkdir(parents=True)
                (Path(command[-1]) / "server/conf/settings.py").write_text("", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)
            commands.append(command)
            stdout = output(command) if output else "Ran 8 tests\nOK\n"
            return subprocess.CompletedProcess(command, 0, stdout=stdout)

        with (
            patch.object(module, "find_spec", return_value=None),
            patch.object(module.shutil, "which", return_value="evennia"),
            patch.object(module.subprocess, "run", side_effect=run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr or io.StringIO()),
        ):
            self.assertEqual(module.main(argv), expected)
        return commands

    def settings_text(self, game, command):
        """Read the settings file a test command names, with the host files it imports."""
        name = next(
            part.split("=", 1)[1] if "=" in part else command[command.index(part) + 1]
            for part in command
            if part.startswith("--settings")
        )
        text = (game / "server/conf" / name).read_text(encoding="utf-8")
        parent = re.match(r"from server\.conf\.(\w+) import \*", text)
        if parent and parent.group(1) != "settings":
            text += self.settings_text(game, [f"--settings={parent.group(1)}.py"])
        return text

    def initialized_game(self, directory):
        game = Path(directory) / "game"
        (game / "server/conf").mkdir(parents=True)
        (game / "server/conf/settings.py").write_text("", encoding="utf-8")
        return game

    def test_hosts_without_installer_settings_use_the_links_test_runner(self):
        """Hosts ci_install_contribs.py doesn't configure write the runner themselves."""
        import ci_run_accessibility_tests
        import ci_run_combat_tests
        import ci_run_crafting_core_tests
        import ci_run_lore_item_tests
        import ci_run_moderation_tests
        import ci_run_party_tests

        for module, argv, init in (
            (ci_run_accessibility_tests, [], False),
            (ci_run_combat_tests, [], False),
            (ci_run_crafting_core_tests, [], False),
            (ci_run_moderation_tests, [], False),
            (ci_run_party_tests, [], False),
            (ci_run_lore_item_tests, ["--absent", "evennia_lore"], True),
        ):
            with self.subTest(runner=module.__name__), tempfile.TemporaryDirectory() as directory:
                game = Path(directory) / "game"
                if not init:
                    game = self.initialized_game(directory)
                commands = self.launch(module, [str(game), *argv], game, init)
                self.assertTrue(commands)
                for command in commands:
                    self.assertIn(runner.LINKS_TEST_RUNNER, self.settings_text(game, command))

    def test_contest_runner_checks_all_present_methods_and_serial_gates(self):
        import ci_run_rp_contest_tests as contest_runner

        with tempfile.TemporaryDirectory() as directory:
            game = self.initialized_game(directory)
            commands = []

            def contest_row(item):
                class_name, method = item.split(".", 1)
                module = contest_runner.REQUIRED_MODULES[class_name]
                return f"{method} ({module}.{class_name}.{method}) ... ok"

            def result_for(command, **_kwargs):
                commands.append(command)
                racing = "test_concurrency" in command[-1]
                upgrading = "test_upgrade" in command[-1]
                if racing:
                    required = contest_runner.REQUIRED_RACES
                elif upgrading:
                    required = contest_runner.REQUIRED_UPGRADE
                else:
                    required = (
                        contest_runner.PROFILE_TEST,
                        *contest_runner.REQUIRED_CORE,
                        *contest_runner.REQUIRED_ALL_PRESENT,
                        *(
                            method
                            for methods in contest_runner.REQUIRED_BY_PARTNER.values()
                            for method in methods
                        ),
                    )
                rows = [contest_row(item) for item in required]
                if racing or upgrading:
                    rows[0] = "  Applying typeclasses.0017_use_index_together_in_tags..." + rows[0]
                return subprocess.CompletedProcess(
                    command, 0, stdout="\n".join(rows) + f"\nRan {len(rows)} tests\nOK\n"
                )

            with (
                patch.object(contest_runner, "find_spec", return_value=object()),
                patch.object(contest_runner.shutil, "which", return_value="evennia"),
                patch.object(contest_runner.subprocess, "run", side_effect=result_for),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(contest_runner.main([str(game), "--serial-races"]), 0)

            self.assertEqual(len(commands), 3)
            self.assertIn("contest_test_settings.py", commands[0])
            self.assertIn("contest_race_settings.py", commands[1])
            self.assertIn("contest_upgrade_settings.py", commands[2])
            profile_settings = (game / "server/conf/contest_test_settings.py").read_text(
                encoding="utf-8"
            )
            self.assertIn("'evennia_social': True", profile_settings)
            race_settings = (game / "server/conf/contest_race_settings.py").read_text(
                encoding="utf-8"
            )
            self.assertIn("contest_races.sqlite3", race_settings)
            upgrade_settings = (game / "server/conf/contest_upgrade_settings.py").read_text(
                encoding="utf-8"
            )
            self.assertIn("contest_upgrade.sqlite3", upgrade_settings)
            self.assertIn("RP_CONTEST_UPGRADE_TESTS = True", upgrade_settings)

    def test_npc_runner_requires_the_registered_contest_case_for_each_profile(self):
        import ci_run_npc_tests as npc_runner

        for present, method, args in (
            (
                True,
                "test_real_contest_command_uses_npc_identity_and_stats",
                [],
            ),
            (
                False,
                "test_contest_absence_does_not_import_or_register_command",
                ["--absent", "evennia_rp_contest"],
            ),
        ):
            with self.subTest(present=present), tempfile.TemporaryDirectory() as directory:
                game = self.initialized_game(directory)
                row = f"{method} (ci_npc_partner_tests.NPCPartnerSeams.{method}) ... ok"
                result = subprocess.CompletedProcess(
                    [], 0, stdout=f"{row}\nRan 1 test in 0.1s\nOK\n"
                )
                with (
                    patch.object(
                        npc_runner, "find_spec", return_value=object() if present else None
                    ),
                    patch.object(npc_runner.shutil, "which", return_value="evennia"),
                    patch.object(npc_runner.subprocess, "run", return_value=result) as launch,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(npc_runner.main([str(game), *args]), 0)
                self.assertIn("--verbosity=2", launch.call_args.args[0])
                self.assertIn("ci_npc_partner_tests", launch.call_args.args[0])

    def test_contest_runner_records_absent_partner_expectations(self):
        import ci_run_rp_contest_tests as contest_runner

        absent = list(contest_runner.PARTNERS)
        with tempfile.TemporaryDirectory() as directory:
            game = self.initialized_game(directory)
            command_output = [contest_runner.PROFILE_TEST, *contest_runner.REQUIRED_CORE]
            rows = []
            for item in command_output:
                class_name, method = item.split(".", 1)
                module = contest_runner.REQUIRED_MODULES[class_name]
                rows.append(f"{method} ({module}.{class_name}.{method}) ... ok")
            output = "\n".join(rows) + f"\nRan {len(rows)} tests\nOK\n"
            with (
                patch.object(contest_runner, "find_spec", return_value=None),
                patch.object(contest_runner.shutil, "which", return_value="evennia"),
                patch.object(
                    contest_runner.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=output),
                ),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                argv = [str(game)]
                for name in absent:
                    argv.extend(("--absent", name))
                self.assertEqual(
                    contest_runner.main(argv),
                    0,
                )
            text = (game / "server/conf/contest_test_settings.py").read_text(encoding="utf-8")
            self.assertIn("'evennia_scenes': False", text)
            self.assertIn("'evennia_npcs': False", text)

    def test_contest_kernel_only_registers_exact_core_packages(self):
        import ci_run_rp_contest_tests as contest_runner

        with tempfile.TemporaryDirectory() as directory:
            game = self.initialized_game(directory)
            required = (contest_runner.PROFILE_TEST, *contest_runner.REQUIRED_CORE)
            rows = []
            for item in required:
                class_name, method = item.split(".", 1)
                module = contest_runner.REQUIRED_MODULES[class_name]
                rows.append(f"{method} ({module}.{class_name}.{method}) ... ok")
            result = subprocess.CompletedProcess(
                [], 0, stdout="\n".join(rows) + f"\nRan {len(rows)} tests\nOK\n"
            )
            with (
                patch.object(contest_runner, "find_spec", return_value=None),
                patch.object(contest_runner.shutil, "which", return_value="evennia"),
                patch.object(contest_runner.subprocess, "run", return_value=result),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(contest_runner.main([str(game), "--kernel-only"]), 0)

            settings_text = (game / "server/conf/contest_test_settings.py").read_text(
                encoding="utf-8"
            )
            self.assertIn(
                "INSTALLED_APPS += ['evennia_links', 'evennia_rp_rules', 'evennia_rp_contest']",
                settings_text,
            )
            self.assertIn("MD5PasswordHasher", settings_text)
            self.assertIn("evennia_links.testing.TestRunner", settings_text)
            self.assertIn("RP_CONTEST_KERNEL_ONLY = True", settings_text)

    def test_long_suites_run_in_parallel_and_file_backed_races_serially(self):
        import ci_run_crafting_tests
        import ci_run_lore_item_tests
        import ci_run_rp_sandbox_tests

        for module, argv, serial_runs in (
            (ci_run_rp_sandbox_tests, [], 0),
            (ci_run_crafting_tests, [], 1),
            (ci_run_lore_item_tests, [], 0),
        ):
            with self.subTest(runner=module.__name__), tempfile.TemporaryDirectory() as directory:
                game = Path(directory) / "game"
                commands = self.launch(module, [str(game), *argv], game)
                self.assertIn(runner.PARALLEL, commands[0])
                self.assertEqual(len(commands), 1 + serial_runs)
                for command in commands[1:]:
                    self.assertNotIn(runner.PARALLEL, command)
                    self.assertIn(runner.RACE_VERBOSITY, command)
                    self.assertIn("races.sqlite3", self.settings_text(game, command))

        for argv, serial_runs in ((["--building"], 1), (["--calendar", "present"], 0)):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory:
                game = self.initialized_game(directory)
                commands = self.launch(runner, [str(game), *argv], game)
                self.assertIn(runner.PARALLEL, commands[0])
                self.assertEqual(len(commands), 1 + serial_runs)
                for command in commands[1:]:
                    self.assertNotIn(runner.PARALLEL, command)
                    self.assertIn(runner.RACE_VERBOSITY, command)
                    self.assertIn("races.sqlite3", self.settings_text(game, command))

        import ci_run_moderation_tests

        with self.subTest(runner="ci_run_moderation_tests"), tempfile.TemporaryDirectory() as d:
            game = self.initialized_game(d)
            commands = self.launch(ci_run_moderation_tests, [str(game)], game)
            self.assertEqual(len(commands), 2)
            self.assertNotIn(runner.RACE_VERBOSITY, commands[0])
            self.assertNotIn(runner.PARALLEL, commands[1])
            self.assertIn(runner.RACE_VERBOSITY, commands[1])
            self.assertIn("races.sqlite3", self.settings_text(game, commands[1]))

    def test_race_steps_fail_when_a_race_skips_for_want_of_a_file_backed_database(self):
        """Each runner's race step returns race_exit_code, not just a positive count."""
        import ci_run_crafting_tests
        import ci_run_moderation_tests

        skipped = (
            "test_x (m.C.test_x) ... skipped 'Needs a file-backed test database: "
            "SQLite in memory fails competing writers at once'\n\n"
            "Ran 1 test in 0.001s\n\nOK (skipped=1)\n"
        )

        def output(command):
            return skipped if runner.RACE_VERBOSITY in command else "Ran 8 tests\nOK\n"

        # A race step that only checked the count would pass this output.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.test_exit_code(subprocess.CompletedProcess([], 0, skipped)), 0)

        for module, argv, initialized in (
            (runner, ["--building"], True),
            (ci_run_crafting_tests, [], False),
            (ci_run_moderation_tests, [], True),
        ):
            with self.subTest(runner=module.__name__), tempfile.TemporaryDirectory() as directory:
                game = self.initialized_game(directory) if initialized else Path(directory) / "game"
                stderr = io.StringIO()
                commands = self.launch(
                    module, [str(game), *argv], game, output=output, expected=1, stderr=stderr
                )
                self.assertIn(runner.RACE_VERBOSITY, commands[-1])
                self.assertIn("skipped for want of a file-backed database", stderr.getvalue())


class TestRPTrackerRunner(unittest.TestCase):
    """ci_run_rptracker_tests.py: real absence, the right labels, a real count."""

    launch = TestRunnerHosts.launch
    initialized_game = TestRunnerHosts.initialized_game

    def test_an_importable_partner_named_absent_is_refused(self):
        import ci_run_rptracker_tests

        with tempfile.TemporaryDirectory() as directory:
            game = self.initialized_game(directory)
            with (
                patch.object(ci_run_rptracker_tests, "find_spec", return_value=object()),
                contextlib.redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit),
            ):
                ci_run_rptracker_tests.main([str(game), "--absent", "evennia_maps"])
        self.assertIn("still importable", stderr.getvalue())

    def test_the_fixture_runs_with_the_suite_or_alone_without_the_tracker(self):
        import ci_run_rptracker_tests

        for argv, labels in (
            ([], ["ci_rptracker_partner_tests", "evennia_rptracker"]),
            (["--absent", "evennia_social"], ["ci_rptracker_partner_tests", "evennia_rptracker"]),
            (["--absent", "evennia_rptracker"], ["ci_rptracker_partner_tests"]),
        ):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory:
                game = self.initialized_game(directory)
                commands = self.launch(ci_run_rptracker_tests, [str(game), *argv], game)
                self.assertEqual(len(commands), 1)
                self.assertEqual(commands[0][-len(labels) :], labels)
                self.assertIn("--settings=settings.py", commands[0])
                self.assertTrue((game / "ci_rptracker_partner_tests.py").is_file())

    def test_a_run_with_no_tests_cannot_pass(self):
        import ci_run_rptracker_tests

        with tempfile.TemporaryDirectory() as directory:
            game = self.initialized_game(directory)
            self.launch(
                ci_run_rptracker_tests,
                [str(game)],
                game,
                output=lambda command: "Ran 0 tests\nOK\n",
                expected=1,
            )


if __name__ == "__main__":
    unittest.main()
