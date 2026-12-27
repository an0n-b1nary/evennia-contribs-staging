# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Select the CI partner jobs a change can affect.

A pull request runs lint and the main suite, plus only the partner jobs whose
contribs, or the files they read, it touches. Pushes to main, the nightly run
and manual runs pass --all and run every job.

A job runs when a changed contrib, or any contrib depending on it through hard
dependencies or optional extras (transitively), is one the job installs. It
also runs when a file it reads outside contribs/ changes. Top-level docs and
lint-only files select nothing. Any other path selects every job, so an
unclassified file fails safe.

Prints the selected jobs and populated Inbox profiles as JSON lists for
$GITHUB_OUTPUT and explains the choice on stderr.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import subprocess
import sys
import tomllib

from ci_install_contribs import discover_contribs, requirement_name

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EVERY_CONTRIB = None

# Profile name in ci.yml -> sources it exercises, runner and any extra files it
# reads. The dependency graph covers the packages those sources depend on.
# notices-topics runs the Topics step; notices-sources runs the other upgrades.
NOTICE_UPGRADES = {
    "topics": (
        {
            "evennia_boards",
            "evennia_calendar",
            "evennia_lore",
            "evennia_plots",
            "evennia_regions",
            "evennia_scenes",
        },
        ("scripts/ci_run_topics_upgrade.py",),
    ),
    "resources": (
        {"evennia_rp_resources", "evennia_plots"},
        ("scripts/ci_run_resources_notices_upgrade.py",),
    ),
    "xp": ({"evennia_xp"}, ("scripts/ci_run_xp_notices_upgrade.py",)),
    "plots": ({"evennia_plots"}, ("scripts/ci_run_plots_notices_upgrade.py",)),
    # The live page command also uses Moderation's communication policy.
    "social": (
        {"evennia_social", "evennia_moderation"},
        ("scripts/ci_run_social_notices_upgrade.py",),
    ),
    "boards": ({"evennia_boards"}, ("scripts/ci_run_boards_notices_upgrade.py",)),
    "moderation": ({"evennia_moderation"}, ("scripts/ci_run_moderation_notices_upgrade.py",)),
    "lore": ({"evennia_lore"}, ("scripts/ci_run_lore_notices_upgrade.py",)),
    "calendar": ({"evennia_calendar"}, ("scripts/ci_run_calendar_notices_upgrade.py",)),
    "pre-foundation": (
        {"evennia_boards", "evennia_calendar", "evennia_lore", "evennia_moderation"},
        ("scripts/ci_run_notices_upgrade.py", "scripts/ci_notices_partner_tests.py"),
    ),
}
NOTICE_SOURCE_UPGRADE_PATHS = tuple(
    path for name, (_, reads) in NOTICE_UPGRADES.items() if name != "topics" for path in reads
)

SHARED_NOTICE_CONTRIBS = {"evennia_links", "evennia_notices"}
SHARED_NOTICE_UPGRADE_PATHS = (
    # The pre-foundation runner also supplies helpers to the source runners.
    "scripts/ci_run_notices_upgrade.py",
    # Its source-row snapshot imports the shared table rename map.
    "scripts/downstream_schema_renames.py",
    "example_game/server/conf/",
    # Social registers a presentation policy used by every notice source.
    "contribs/game_systems/evennia_social/apps.py",
    "contribs/game_systems/evennia_social/ignore.py",
    "contribs/game_systems/evennia_social/integrations/ignoring.py",
)

LIVE_PLAYTEST_PATHS = ("example_game/", "scripts/playtest.py", "scripts/playtesting/")
NOTICE_TEST_INPUTS = (
    "scripts/ci_run_notices_tests.py",
    "scripts/ci_notices_partner_tests.py",
    "scripts/ci_plot_follow_mixed_tests.py",
)

# Job name in ci.yml -> (contribs it installs and exercises, other paths it
# reads). EVERY_CONTRIB marks jobs that install every contrib. Partners
# a job only verifies as absent aren't listed: their changes can't reach it.
JOBS = {
    "notices-topics": (
        {
            "evennia_notices",
            "evennia_boards",
            "evennia_calendar",
            "evennia_lore",
            "evennia_plots",
            "evennia_posing",
            "evennia_regions",
            "evennia_scenes",
            "evennia_social",
        },
        (*NOTICE_TEST_INPUTS, "scripts/ci_run_topics_upgrade.py"),
    ),
    "notices-partners": (
        EVERY_CONTRIB,
        # The runner copies the fixture module into each host game.
        NOTICE_TEST_INPUTS,
    ),
    # Reads every upgrade input outside contribs/, so a change that selects a
    # populated upgrade also selects the job that runs it.
    "notices-sources": (
        EVERY_CONTRIB,
        (
            *NOTICE_TEST_INPUTS,
            "scripts/ci_run_resources_tests.py",
            "scripts/ci_resources_partner_tests.py",
            # The upgrades copy the base commit's example game but run the
            # current settings.
            "example_game/server/conf/",
            *NOTICE_SOURCE_UPGRADE_PATHS,
        ),
    ),
    "lore-items-partners": (
        {"evennia_lore", "evennia_rp_crafting", "evennia_rp_resources", "evennia_rp_equipment"},
        ("scripts/ci_run_lore_item_tests.py", "example_game/"),
    ),
    "calendar-partners": (
        {
            "evennia_calendar",
            "evennia_plots",
            "evennia_maps",
            "evennia_regions",
            "evennia_scenes",
            "evennia_building",
            "evennia_lore",
            "evennia_social",
            # The fixture asserts the tracker's rp_now and recent_rp_seconds keys.
            "evennia_rptracker",
        },
        (
            "scripts/ci_partner_tests.py",
            "example_game/web/templates/rest_framework/api.html",
        ),
    ),
    "building-partners": (
        {
            "evennia_building",
            "evennia_maps",
            "evennia_regions",
            "evennia_jobs",
            "evennia_moderation",
            "evennia_economy",
            "evennia_social",
        },
        ("scripts/ci_building_partner_tests.py",),
    ),
    "places-partners": (
        {
            "evennia_links",
            "evennia_posing",
            "evennia_building",
            "evennia_scenes",
            "evennia_rptracker",
            "evennia_npcs",
            "evennia_rp_contest",
            "evennia_social",
            "evennia_rp_combat",
            "evennia_rp_crafting",
        },
        (
            "scripts/ci_run_places_tests.py",
            "scripts/ci_places_partner_tests.py",
            "scripts/playtest.py",
            "scripts/test_playtest.py",
            "scripts/playtesting/scenarios.py",
            "example_game/server/conf/settings.py",
            "example_game/commands/default_cmdsets.py",
            "example_game/world/sandbox/apps.py",
            "example_game/world/sandbox/glue.py",
            "example_game/world/sandbox/test_places.py",
            "example_game/world/sandbox/management/commands/seed_sandbox.py",
        ),
    ),
    "resources-partners": (
        {
            "evennia_rp_resources",
            "evennia_maps",
            "evennia_regions",
            "evennia_plots",
            "evennia_notices",
            "evennia_social",
            "evennia_rptracker",
            "evennia_economy",
        },
        ("scripts/ci_run_resources_tests.py", "scripts/ci_resources_partner_tests.py"),
    ),
    "economy-partners": (
        {
            "evennia_economy",
            "evennia_rp_resources",
            "evennia_rp_crafting",
            "evennia_jobs",
            "evennia_moderation",
            "evennia_building",
            "evennia_rp_equipment",
            "evennia_notices",
        },
        (
            "scripts/ci_run_economy_tests.py",
            "scripts/ci_economy_partner_tests.py",
            "scripts/ci_run_economy_notices_upgrade.py",
            "scripts/ci_run_notices_upgrade.py",
            "scripts/downstream_schema_renames.py",
            "example_game/server/conf/settings.py",
        ),
    ),
    "crafting-partners": (
        {
            "evennia_rp_crafting",
            "evennia_economy",
            "evennia_rp_equipment",
            "evennia_accessibility",
            "evennia_building",
            "evennia_scenes",
        },
        ("scripts/ci_run_crafting_tests.py", "example_game/"),
    ),
    "rp-contest-partners": (
        {
            "evennia_rp_contest",
            "evennia_rp_rules",
            "evennia_scenes",
            "evennia_rptracker",
            "evennia_rp_chargen",
            "evennia_npcs",
            "evennia_social",
            "evennia_rp_equipment",
        },
        ("scripts/ci_run_rp_contest_tests.py",),
    ),
    "sandbox": (EVERY_CONTRIB, ("scripts/ci_run_rp_sandbox_tests.py", "example_game/")),
    "rp-sandbox": (
        {
            "evennia_scenes",
            "evennia_rptracker",
            "evennia_xp",
            "evennia_rp_chargen",
            "evennia_rp_equipment",
            "evennia_rp_contest",
        },
        ("scripts/ci_run_rp_sandbox_tests.py", "example_game/"),
    ),
    "crafting-independent": (
        {"evennia_rp_crafting", "evennia_rp_resources"},
        ("scripts/ci_run_crafting_core_tests.py",),
    ),
    "accessibility-independent": (
        {"evennia_accessibility"},
        ("scripts/ci_run_accessibility_tests.py",),
    ),
    "rptracker-partners": (
        {"evennia_rptracker", "evennia_maps", "evennia_social", "evennia_scenes"},
        # The runner copies the fixture module into each host game.
        ("scripts/ci_run_rptracker_tests.py", "scripts/ci_rptracker_partner_tests.py"),
    ),
    "npc-partners": (
        {
            "evennia_npcs",
            "evennia_scenes",
            "evennia_plots",
            "evennia_rp_contest",
            "evennia_posing",
            "evennia_social",
            "evennia_rptracker",
            "evennia_xp",
            "evennia_rp_chargen",
            "evennia_rp_equipment",
        },
        ("scripts/ci_run_npc_tests.py", "scripts/ci_npc_partner_tests.py"),
    ),
    "live-playtest": (
        EVERY_CONTRIB,
        (*LIVE_PLAYTEST_PATHS, "scripts/test_playtest.py", "scripts/test_playtest_interactive.py"),
    ),
    "live-playtest-nightly": (EVERY_CONTRIB, LIVE_PLAYTEST_PATHS),
    "moderation-partners": (
        {
            "evennia_jobs",
            "evennia_moderation",
            "evennia_posing",
            "evennia_social",
            "evennia_boards",
            "evennia_rptracker",
        },
        ("scripts/ci_run_moderation_tests.py",),
    ),
    "boards-partners": (
        {"evennia_boards", "evennia_social"},
        (
            "scripts/ci_run_boards_without_social.py",
            "scripts/ci_test_boards_populated_upgrade.py",
        ),
    ),
    "combat-independent": (
        {"evennia_rp_rules", "evennia_rp_combat", "evennia_npcs"},
        ("scripts/ci_run_combat_tests.py",),
    ),
    "party-independent": (
        {"evennia_rp_rules", "evennia_rp_combat", "evennia_rp_party", "evennia_rp_contest"},
        ("scripts/ci_run_party_tests.py",),
    ),
}

# Paths no partner job reads: top-level docs, editor and repo settings, and
# files only lint, the main suite or other workflows use. Lint and the main
# suite run on every pull request.
NO_PARTNER_JOB = (
    "*.md",
    "LICENSE",
    ".editorconfig",
    ".gitignore",
    ".anonymity-patterns.example",
    "*.code-workspace",
    "pyproject.toml",
    ".pre-commit-config.yaml",
    ".github/workflows/anonymity-issues.yml",
    ".github/workflows/downstream.yml",
    "scripts/*.md",
    "scripts/*anonymity*.py",
    "scripts/*file_issue.py",
    "scripts/*check_contrib_versions.py",
    "scripts/*check_templates.py",
    "scripts/*check_command_syntax.py",
    "scripts/command_syntax_allowlist.txt",
    "scripts/*downstream*.py",
    "scripts/calibrate_*.py",
    "scripts/ui_shots.py",
    "scripts/ci_run_tests.py",
    "scripts/test_ci_install_contribs.py",
    "scripts/test_ci_profile.py",
    "scripts/test_ci_run_partner_tests.py",
    "scripts/test_ci_run_notices_tests.py",
    "scripts/test_ci_run_places_tests.py",
    "scripts/test_ci_scope.py",
)


def partner_graph(root: pathlib.Path) -> dict[str, set[str]]:
    """Map each contrib's app label to the sibling labels it requires or can use."""
    contribs = discover_contribs(root)
    labels = {contrib.name: contrib.label for contrib in contribs}
    graph = {}
    for contrib in contribs:
        with (contrib.path / "pyproject.toml").open("rb") as f:
            project = tomllib.load(f).get("project", {})
        extras = project.get("optional-dependencies", {}).values()
        names = set(contrib.requires).union(
            requirement_name(req) for reqs in extras for req in reqs
        )
        graph[contrib.label] = {labels[name] for name in names if name in labels} - {contrib.label}
    return graph


def dependents(changed: set[str], graph: dict[str, set[str]]) -> set[str]:
    """Return `changed` plus every contrib that reaches one of them through `graph`."""
    affected = set(changed)
    grew = True
    while grew:
        grew = False
        for label, partners in graph.items():
            if label not in affected and partners & affected:
                affected.add(label)
                grew = True
    return affected


def select_checks(
    paths: list[str], root: pathlib.Path = REPO_ROOT / "contribs"
) -> tuple[list[str], list[str], list[str]]:
    """Return the jobs, populated Inbox profiles and reasons for changed paths."""
    changed, direct, reasons = set(), set(), []
    for path in paths:
        parts = path.split("/")
        if parts[0] == "contribs" and len(parts) > 3:
            changed.add(parts[2])
            continue
        readers = {
            job for job, (_, reads) in JOBS.items() if any(path.startswith(r) for r in reads)
        }
        if readers:
            direct |= readers
            reasons.append(f"{path}: read by {', '.join(sorted(readers))}")
        elif not any(
            # `*` would cross `/`, so a pattern only matches at its own depth.
            path.count("/") == pattern.count("/") and fnmatch.fnmatchcase(path, pattern)
            for pattern in NO_PARTNER_JOB
        ):
            return (
                list(JOBS),
                list(NOTICE_UPGRADES),
                [f"{path}: not classified, so every job and upgrade runs"],
            )
    graph = partner_graph(root)
    affected = dependents(changed, graph)
    if changed:
        reasons.append(f"changed contribs: {', '.join(sorted(changed))}")
        reasons.append(f"with dependents: {', '.join(sorted(affected))}")
    for job, (contribs, _) in JOBS.items():
        if affected and (contribs is EVERY_CONTRIB or contribs & affected):
            direct.add(job)
    shared_upgrade_paths = any(
        path.startswith(pattern) if pattern.endswith("/") else path == pattern
        for path in paths
        for pattern in SHARED_NOTICE_UPGRADE_PATHS
    )
    if SHARED_NOTICE_CONTRIBS & affected or changed - graph.keys() or shared_upgrade_paths:
        upgrades = list(NOTICE_UPGRADES)
        reasons.append("shared Inbox inputs or unknown contribs changed, so every upgrade runs")
    else:
        upgrades = [
            name
            for name, (sources, reads) in NOTICE_UPGRADES.items()
            if sources & affected or any(path in paths for path in reads)
        ]
    if "topics" in upgrades:
        direct.add("notices-topics")
    if any(name != "topics" for name in upgrades):
        direct.add("notices-sources")
    return [job for job in JOBS if job in direct], upgrades, reasons


def changed_paths(base: str, head: str) -> list[str]:
    """List files changed between two revisions, renames as both old and new paths."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", base, head],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--all", action="store_true", help="run every job")
    source.add_argument("--diff", nargs=2, metavar=("BASE", "HEAD"))
    source.add_argument("--paths", nargs="+", metavar="PATH")
    args = parser.parse_args(argv)
    if args.all:
        jobs, upgrades, reasons = list(JOBS), list(NOTICE_UPGRADES), ["full run"]
    else:
        jobs, upgrades, reasons = select_checks(args.paths or changed_paths(*args.diff))
    for reason in reasons:
        print(reason, file=sys.stderr)
    print(f"selected: {', '.join(jobs) or 'no partner jobs'}", file=sys.stderr)
    print(f"populated Inbox upgrades: {', '.join(upgrades) or 'none'}", file=sys.stderr)
    print(f"jobs={json.dumps(jobs)}")
    print(f"notice_upgrades={json.dumps(upgrades)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
