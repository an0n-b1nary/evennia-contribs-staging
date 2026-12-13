"""Build the public golden database from a fresh, isolated sandbox copy.

Run with the sandbox venv's Python from any directory. No live database or
secret settings are copied. Credentials stay in gitignored ci_game/.
"""

import argparse
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

GAME = Path(__file__).resolve().parents[1]
ROOT = GAME.parent


def audit(snapshot):
    """Fail closed before publishing a snapshot, including its binary contents."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from _anonymity_patterns import load_patterns

    patterns = load_patterns()  # Missing local policy is an error.
    text = snapshot.read_bytes().decode("utf-8", errors="ignore")
    if any(pattern.search(text) for pattern in patterns):
        raise ValueError("Snapshot failed the anonymity guard")
    with sqlite3.connect(snapshot) as database:
        if database.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Snapshot failed SQLite integrity checking")
        if database.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Snapshot contains broken foreign keys")
        accounts = database.execute(
            "SELECT username, email, password FROM accounts_accountdb"
        ).fetchall()
        if len(accounts) != 1 or accounts[0][:2] != ("admin", ""):
            raise ValueError(
                "Snapshot must contain only the purpose-made admin with an empty email"
            )
        if not accounts[0][2].startswith("pbkdf2_sha256$"):
            raise ValueError("Snapshot must use the production PBKDF2 hasher")


def build(scratch):
    """Worker: initialize Evennia without starting a portal/server."""
    if scratch.parent != ROOT / "ci_game" or not scratch.name.startswith("golden-"):
        raise ValueError("Golden fixtures require an isolated local builder directory")
    os.chdir(scratch)
    sys.path.insert(0, str(scratch))
    os.environ["DJANGO_SETTINGS_MODULE"] = "server.conf.settings"
    import django

    django.setup()
    import evennia

    evennia._init()
    from django.core.management import call_command
    from django.db import connections
    from evennia.accounts.models import AccountDB
    from evennia.server import initial_setup
    from evennia.server.models import ServerConfig

    credentials = json.loads((scratch / "credentials.json").read_text(encoding="utf-8"))
    call_command("migrate", interactive=False, verbosity=0)
    admin = AccountDB.objects.create_superuser(**credentials)
    initial_setup.create_objects()
    initial_setup.at_initial_setup()
    ServerConfig.objects.conf("last_initial_setup_step", "done")
    call_command("seed_sandbox", verbosity=0)
    from world.sandbox.notices_seed import (
        emit_calendar_demo_notices,
        emit_demo_notices,
        emit_lore_demo_notices,
        emit_moderation_demo_notices,
        emit_plot_demo_notice,
        emit_plot_follow_demo,
        emit_social_demo_notice,
        emit_topic_demo,
    )

    character = next(iter(admin.characters.all()), None)
    if character is None:
        raise ValueError("Golden builder requires its explicitly created admin character")
    from evennia.objects.models import ObjectDB

    for kind in ("account", "character", "history", "offer"):
        if not ObjectDB.objects.filter(
            db_tags__db_key=f"notice-template-{kind}", db_tags__db_category="sandbox"
        ).exists():
            raise ValueError("Golden notices require exact synthetic subject templates")
    emit_demo_notices(admin, character)
    emit_calendar_demo_notices(admin, character)
    emit_lore_demo_notices(admin, character)
    emit_moderation_demo_notices(admin, character)
    emit_plot_demo_notice(admin, character, golden=True)
    emit_plot_follow_demo(admin, character)
    emit_topic_demo(admin, character)
    emit_social_demo_notice(admin, character, golden=True)
    from evennia_xp.awards import record_xp
    from evennia_xp.models import XPLog, XPNoticeReceipt

    payout = record_xp(
        character.pk,
        "3.50",
        XPLog.SourceType.MANUAL_GRANT,
        0,
        character_name=character.key,
        reason="Synthetic sandbox payout",
    )
    if not XPNoticeReceipt.objects.filter(
        summary__character_id=character.pk,
        week=payout.week,
        state=XPNoticeReceipt.State.TRANSFERRED,
    ).exists():
        raise ValueError("Golden XP payout did not reach Inbox")
    from evennia_links.guests import is_guest
    from evennia_links.notices import NoticeContext, authorize_context
    from evennia_links.runtime import get
    from evennia_notices.services import project
    from evennia_rp_resources.batch import run_weekly_batch
    from evennia_rp_resources.models import ResourceNoticeReceipt

    context = NoticeContext(admin, character)
    if (
        admin.pk != 1
        or not admin.is_superuser
        or is_guest(character)
        or not authorize_context(context)
        or not get("RP_RESOURCES_REVEALED")
    ):
        raise ValueError("Golden Resources award requires the revealed sandbox admin character")
    period = "sandbox-notice-example"
    report = run_weekly_batch(period, characters=[character])
    if (
        report["errors"]
        or not ResourceNoticeReceipt.objects.filter(
            character=character, weekly__week=period, state=ResourceNoticeReceipt.State.TRANSFERRED
        ).exists()
        or not any(
            item.notice.source == "resources" and "This week you gathered" in item.text
            for item in project(context)
        )
    ):
        raise ValueError("Golden Resources award did not reach the rendered Inbox")
    from evennia_economy.batch import run_weekly_batch as run_economy_batch
    from evennia_economy.models import EconomyNoticeReceipt

    if not get("RP_ECONOMY_REVEALED") or get("RP_ECONOMY_FROZEN"):
        raise ValueError("Golden Economy income requires the revealed, open sandbox economy")
    report = run_economy_batch(period, characters=[character])
    if (
        report["errors"]
        or not EconomyNoticeReceipt.objects.filter(
            character=character, ubi__week=period, state=EconomyNoticeReceipt.State.TRANSFERRED
        ).exists()
        or not any(
            item.notice.source == "economy" and "Weekly income" in item.text
            for item in project(context)
        )
    ):
        raise ValueError("Golden Economy income did not reach the rendered Inbox")
    connections.close_all()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        build(args.worker.resolve())
        return
    # This is intentionally a new directory every time, never an existing game.
    scratch = ROOT / "ci_game" / f"golden-{uuid.uuid4().hex}"
    shutil.copytree(
        GAME,
        scratch,
        ignore=shutil.ignore_patterns(
            "*.db3*",
            "secret_settings.py",
            "__pycache__",
            "*.pyc",
            "*.log*",
            "*.pid",
            "*.restart",
            ".static",
            ".media",
        ),
    )
    (scratch / "credentials.json").write_text(
        json.dumps({"username": "admin", "email": "", "password": secrets.token_urlsafe(48)}),
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--worker", str(scratch)],
        stdin=subprocess.DEVNULL,
        check=True,
    )
    snapshot = scratch / "golden.db3"
    with (
        sqlite3.connect(scratch / "server/evennia.db3") as source,
        sqlite3.connect(snapshot) as target,
    ):
        source.backup(target)
        target.execute("VACUUM")
    audit(snapshot)
    destination = GAME / "server/evennia_default.db3"
    temporary = destination.with_suffix(".db3.tmp")
    shutil.copyfile(snapshot, temporary)
    temporary.replace(destination)
    print(f"Golden database: {destination}")
    print(f"Generated credentials (ignored): {scratch / 'credentials.json'}")


if __name__ == "__main__":
    main()
