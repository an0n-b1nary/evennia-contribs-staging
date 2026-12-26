# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Run Accessibility with only Links, so +readmode works with no sender installed."""

import argparse
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

from ci_run_partner_tests import LINKS_TEST_RUNNER, test_exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_dir", type=Path)
    args = parser.parse_args(argv)
    for partner in (
        "evennia_posing",
        "evennia_social",
        "evennia_npcs",
        "evennia_scenes",
        "evennia_rp_combat",
        "evennia_rp_contest",
        "evennia_rp_crafting",
        "evennia_rp_party",
    ):
        if find_spec(partner) is not None:
            parser.error(f"{partner} is still importable; use a fresh environment")
    game = args.game_dir.resolve()
    if not (game / "server/conf/settings.py").exists():
        parser.error("initialize a disposable Evennia game first")
    launcher = shutil.which("evennia")
    if not launcher:
        parser.error("evennia is not on PATH")
    (game / "server/conf/core_accessibility_settings.py").write_text(
        "from server.conf.settings import *\n"
        "INSTALLED_APPS += ['evennia_links', 'evennia_accessibility']\n"
        "OPTIONS_ACCOUNT_DEFAULT['screenreader_mode'] = ('Plain text', 'Boolean', False)\n"
        "OPTIONS_ACCOUNT_DEFAULT['mute_ambient_effects'] = ('Mute effects', 'Boolean', False)\n"
        "OPTIONS_ACCOUNT_DEFAULT['read_mode'] = ('Hold room lines', 'Boolean', False)\n"
        "OPTIONS_ACCOUNT_DEFAULT['read_names_live'] = ('Your name is live', 'Boolean', True)\n"
        "PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']\n"
        + LINKS_TEST_RUNNER,
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            launcher,
            "test",
            "--settings=core_accessibility_settings.py",
            "evennia_accessibility",
            "evennia_links.test_room_lines",
        ],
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
