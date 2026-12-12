# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Run the RP tracker's map seams with real partners present or physically absent.

Run after ci_install_contribs.py in a fresh venv (ci_profile.py does both).
Repeat --absent for each partner excluded from installation. Runs the fixture
and the tracker's own suite; with the tracker absent, the fixture alone (the
map's fallback). A positive test count is mandatory.
"""

import argparse
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from ci_run_partner_tests import test_exit_code

PARTNERS = ("evennia_maps", "evennia_social", "evennia_scenes", "evennia_rptracker")
FIXTURE = "ci_rptracker_partner_tests"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_dir", type=Path)
    parser.add_argument("--absent", action="append", default=[], choices=PARTNERS)
    args = parser.parse_args(argv)
    for partner in args.absent:
        if find_spec(partner) is not None:
            parser.error(f"{partner} is still importable; use a fresh environment with it excluded")
    game = args.game_dir.resolve()
    if not (game / "server/conf/settings.py").is_file():
        parser.error(f"no disposable game settings in {game}")
    launcher = shutil.which("evennia")
    if not launcher:
        parser.error("evennia is not on PATH")
    shutil.copyfile(Path(__file__).with_name(f"{FIXTURE}.py"), game / f"{FIXTURE}.py")
    labels = [FIXTURE]
    if "evennia_rptracker" not in args.absent:
        labels.append("evennia_rptracker")
    result = subprocess.run(
        [launcher, "test", "--settings=settings.py", *labels],
        cwd=game,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return test_exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
