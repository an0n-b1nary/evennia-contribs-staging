# AGENTS.md — evennia-contribs-staging

Guidance for coding agents working in this repo, including automated
pipeline agents executing extraction, integration, or verification tasks.

## What this is

Public staging mono-repo for Evennia contribs pre-upstream. Each contrib is
a pip-installable package under `contribs/<category>/<name>/`. `example_game/`
is a scaffolded Evennia 6.x game that installs and wires every contrib — the
reference integration and living sandbox.

**This repo is public and anonymity-guarded.** Never reference the private
source project, its repo, its domain, or its module layout — except in the
deliberately curated `MIGRATION_NOTES.md` prose. Public-facing terms: "the
source project", "an upstream MUSH game". The pre-commit anonymity guard
(`scripts/anonymity_guard.py`) enforces this on every commit, including
import-statement forms of source-tree paths (`from world.<app> …`), and it
must pass on every commit. `PLAN.md` is gitignored and must stay that way.

**Issues and comments are not commits, so no hook protects them.** Never call
`gh issue create` or `gh issue comment` against this repo directly. Use:

```bash
python scripts/file_issue.py create --title "..." --body-file draft.md --label chore
python scripts/file_issue.py comment 7 --body-file reply.md
python scripts/file_issue.py create --title "..." --body-file draft.md --dry-run
```

It scans the title and the body, fails closed when `.anonymity-patterns` is
absent, and calls `gh` only once both are clean. A server-side sweep
(`.github/workflows/anonymity-issues.yml`) redacts anything that gets in by
another route, but it runs *after* GitHub has already emailed the original to
every watcher — treat it as an incident alarm, not as cover.

## Layout

- `contribs/{base_systems,game_systems,rpg,utils}/<name>/` — the packages, each
  with `pyproject.toml`, `README.md`, `CHANGELOG.md`, tests
- `example_game/` — integration game (Evennia scaffold, not a package);
  `server/conf/test_settings.py` is the integration-gate settings module
- `scripts/ci_install_contribs.py`, `scripts/ci_run_tests.py` — CI harness
  (install all contribs into a throwaway game, run every suite). The installer
  installs the selection in one pip call and topo-sorts `INSTALLED_APPS` by
  the contribs' hard `[project] dependencies` on siblings, so declare every
  hard sibling dependency there — an undeclared one registers in path order
  and escapes the check that refuses to exclude a partner something requires
- `scripts/ci_profile.py` — runs one CI partner profile's runner in a fresh
  venv and game of its own; copy a step's command from `ci.yml` to reproduce it
- `.pre-commit-config.yaml` — anonymity guards + ruff; repo-root
  `pyproject.toml` holds the shared ruff config

## Running checks

Use a Python 3.12 venv with `evennia==6.0.0` (pinned to the source project's
runtime — CI installs the same; the contrib packages themselves declare the
wider `evennia>=6.0`) and every contrib installed
editable (`pip install -e`, in dependency order — see the install loop in
`example_game/README.md`; `evennia_links` first, `evennia_posing` before
`evennia_social`).

**Locally, run focused tests:** the smallest test method, class or module
that exercises the change or reproduces a specific failure. A pull request's
GitHub Actions run is the full matrix: `scripts/ci_scope.py` selects the
partner and package-absence profiles, populated upgrades, race suites, sandbox
gate and live playtest the change touches, and the full suite always runs. The
broader commands below are for reproducing one CI failure, or for a broader
local run someone explicitly asked for.

- Lint + anonymity: `pre-commit run --all-files`
- Contrib suites (mirrors CI):
  `evennia --init /tmp/ci_game && python scripts/ci_install_contribs.py /tmp/ci_game && cd /tmp/ci_game && evennia migrate --noinput && evennia test --settings settings.py <app_label> [<app_label> …]`
- Sandbox integration gate:
  `cd example_game && evennia test --settings test_settings.py typeclasses commands world`
- Faster iteration (`--parallel auto`, `--keepdb`, narrow labels): see
  CONTRIBUTING's "Fast local test loop".

## Evennia invocation gotchas (hard-won — read before running anything)

- `--settings` takes a **bare filename** relative to
  `gamedir/server/conf/` (`settings.py`, `test_settings.py`). A dotted path
  (`server.conf.settings`) makes the launcher fail config import and **exit
  0 having run zero tests** — a silently-green run. Always confirm the
  `Ran N tests` line, never trust the exit code alone.
- Always redirect stdin: `evennia … < /dev/null`. First-run superuser
  creation blocks forever when stdin is a pipe.
- Full-suite runs take minutes and print progress as dots; a pause is not
  necessarily a hang. For unattended runs, launch detached
  (`setsid nohup … &`) and poll the log.
- `evennia migrate` on a fresh game dir needs `--noinput < /dev/null`.
- `EvenniaTest` creates two accounts per test — use settings with the fast
  MD5 hasher (throwaway games get it from `ci_install_contribs.py`;
  `example_game` has it in `test_settings.py`).
- **`makemigrations` can write into Evennia itself.** Evennia 6.0.0's own
  models drift from its shipped migrations, and `makemigrations <app>` also
  generates migrations for the apps it depends on — so for a contrib with an
  `ObjectDB` foreign key it writes `objects/0015_…` into `site-packages`, and
  the contrib's migration then depends on a file no real install has. Run it
  with `--dry-run --verbosity 3`, save only the contrib's migration from the
  output, and depend on `("objects", "__first__")` as the existing contribs
  do. Check with `makemigrations <app> --dry-run` ("No changes detected").

## Landing a new contrib — wiring `example_game` is part of the job

**An extraction is not finished when the package is written and its own suite
passes. It is finished when `example_game` installs and exercises it.** Treat
the sandbox wiring as a required phase of every extraction, not a follow-up.

Three classes of defect are invisible to a contrib's own tests and only appear
in a game that loads everything together:

- **Install-order and app-registry faults** — `INSTALLED_APPS` ordering,
  `AppConfig.ready()` gating against partners that really are (or really
  aren't) installed, `AppRegistryNotReady` from an eager model import.
- **Seams under real partners** — a settings registry, signal collector, or
  soft-reference cleanup hook can be unit-tested with a stub on both ends and
  still be wrong. The sandbox is the only place the actual partner packages
  are present, which is the whole point of a seam.
- **Web wiring** — URL includes and namespaces, cross-contrib `{% url %}`
  reverses, template inheritance from `website/base.html`, static discovery,
  DRF router mounting. A `TemplateResponse` is lazy, so view tests asserting
  `status_code` or `context_data` never render the template and never see a
  `NoReverseMatch`.

Minimum wiring checklist: dependency-ordered `pip install -e`;
`INSTALLED_APPS` + a `####`-bannered settings block; commands registered in
`commands/default_cmdsets.py`; any typeclass mixin with its MRO-ordering note;
URL + API mounting if the contrib ships a web surface; `seed_sandbox` content
so the feature is visible rather than an empty page; a seam test in
`world/sandbox/tests.py`; `example_game/README.md` updated; golden DB
re-snapshotted after `evennia migrate`.

Easy to forget and worth doing every time: **make sure CI uninstalls each
optional partner the change touches and confirms the feature degrades instead
of breaking.** The CI
`calendar-partners` job starts fresh environments with calendar present and
actually absent, then runs real map overlay, route, command-import,
rendered-page and API seams plus the maps suite under host settings. This
covers the calendar edge; other optional partners have profiles of their own,
and a new optional edge needs both its present and absent profiles in CI. See
`scripts/ci_run_partner_tests.py`, and CONTRIBUTING.md for the local recipe
when reproducing a failure. A new CI partner job also needs an entry in `JOBS` in
`scripts/ci_scope.py`, which picks the jobs a PR runs; `test_ci_scope.py`
fails until it has one.

## Conventions

- Commit prefixes: `[evennia-<name>]` for per-contrib history
  (`git log --grep="\[evennia-links\]"`); `feat(example_game):`,
  `fix(ci):`, `docs:` conventional style elsewhere.
- Contrib code is developed here first; downstream games consume pinned
  public snapshots. Shared behavior and reusable integrations belong in the
  owning contrib; game content, ruleset values, themes and composition stay
  downstream. Fixes require a regression test verified to fail without the
  fix, plus the relevant reference-game seams. Use `[evennia-<name>] fix:`
  for contrib fixes. Do not mirror changes into legacy downstream copies
  unless a separately authorized maintenance task requires it.
- Preserve migration history shipped in public snapshots. Verify upgrades
  with populated databases as well as fresh installs; stable ruleset and
  catalog identifiers are data compatibility contracts too. Never regenerate
  or squash migrations already consumed by a downstream game.
- Model-bearing contribs: generate migrations, never hand-write; verify
  `makemigrations --check` is clean. Optional partners are integer
  soft-references + gated listeners (see `evennia_links`' README).
- Ruff runs via pre-commit (`ruff` + `ruff-format`); match the existing
  style rather than reformatting wholesale.
