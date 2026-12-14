# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""A read-only projection and exact, source-owned stop actions for follows."""

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, router
from django.dispatch import Signal
from evennia.accounts.models import AccountDB
from evennia.objects.models import ObjectDB

from evennia_links.characters import playable_accounts
from evennia_links.collect import collect_dicts
from evennia_links.guests import is_guest
from evennia_links.notices import NoticeContext, authorize_context

collect_following = Signal()
_REF = re.compile(r"^([a-z][a-z0-9-]{0,15})\.([A-Za-z0-9_-]{32})$")
_SALT = b"evennia_notices.following.v1"
_PROVIDERS = set()


@dataclass(frozen=True)
class FollowingCandidate:
    """Internal source row; identity and removal remain with its provider."""

    provider: str
    scope: str
    kind: str
    title: str
    owner_id: int
    identity: tuple
    remove: object = None


def register_provider(provider, receiver, dispatch_uid):
    """Register one validated disjoint collector provider."""
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", provider):
        raise ValueError("Invalid Following provider name")
    _PROVIDERS.add(provider)
    collect_following.connect(receiver, dispatch_uid=dispatch_uid, weak=False)


def _alias(obj):
    return obj._state.db or DEFAULT_DB_ALIAS


def _same_identity(first, second):
    return (
        first is not None
        and second is not None
        and first.pk == second.pk
        and _alias(first) == _alias(second)
    )


def _persisted_roster(account, using):
    """Read one account's stored playable list without its mutable handler."""
    if router.db_for_read(ObjectDB) != using:
        return []
    try:
        matches = next(
            playable_accounts(AccountDB.objects.using(using).filter(pk=account.pk)), None
        )
    except Exception:
        return []
    if not matches or matches[0] != account.pk:
        return []
    return [char for char in matches[1] if char and _alias(char) == using and not is_guest(char)]


def _character_for(account, selected, using, roster=None):
    if isinstance(selected, bool):
        return None
    if isinstance(selected, int):
        pk = selected
    elif isinstance(selected, str) and selected.isdigit():
        pk = int(selected)
    else:
        return None
    if pk <= 0:
        return None
    roster = _persisted_roster(account, using) if roster is None else roster
    return next((char for char in roster if char.pk == pk), None)


def from_web(request):
    """Resolve the explicit website selection without touching CharactersHandler."""
    account = getattr(request, "user", None)
    using = _alias(account) if isinstance(account, AccountDB) else None
    if (
        not using
        or is_guest(account)
        or not authorize_context(NoticeContext(account, session=None))
    ):
        raise ValueError("Following is unavailable.")
    roster = _persisted_roster(account, using)
    selected = request.session.get("puppet")
    character = _character_for(account, selected, using, roster)
    return NoticeContext(account, character), roster


def from_command(caller, session=None):
    """Resolve one command caller and its originating session, or account scope."""
    if session is None:
        account = caller if isinstance(caller, AccountDB) else getattr(caller, "account", None)
        character = None
    else:
        account = session.get_account()
        using = _alias(account) if isinstance(account, AccountDB) else None
        can_read_character = bool(using and router.db_for_read(ObjectDB) == using)
        puppet = session.get_puppet() if can_read_character else None
        if isinstance(caller, AccountDB):
            if not _same_identity(caller, account):
                raise ValueError("Following is unavailable.")
        elif not _same_identity(caller, puppet):
            raise ValueError("Following is unavailable.")
        character = puppet
    using = _alias(account) if isinstance(account, AccountDB) else None
    if (
        not using
        or is_guest(account)
        or not authorize_context(NoticeContext(account, session=session))
    ):
        raise ValueError("Following is unavailable.")
    roster = _persisted_roster(account, using)
    if character is not None and not any(_same_identity(character, item) for item in roster):
        character = None
    return NoticeContext(account, character, session), roster


def character_authorized(context):
    """Check the same exact account, alias, session and persisted roster boundary."""
    if not isinstance(context, NoticeContext) or context.character is None:
        return False
    account, character = context.account, context.character
    using = _alias(account)
    if not authorize_context(NoticeContext(account, session=context.session)):
        return False
    if _alias(character) != using or router.db_for_read(ObjectDB) != using:
        return False
    if context.session is not None and not _same_identity(context.session.get_puppet(), character):
        return False
    return any(_same_identity(character, item) for item in _persisted_roster(account, using))


def _canonical(candidate, context):
    owner = context.account.pk if candidate.scope == "account" else context.character.pk
    fields = [
        candidate.provider,
        _alias(context.account),
        context.account.pk,
        candidate.scope,
        owner,
        candidate.owner_id,
        candidate.kind,
        *candidate.identity,
    ]
    return json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()


def reference(candidate, context):
    digest = hmac.new(
        (str(settings.SECRET_KEY) + _SALT.decode()).encode(),
        _canonical(candidate, context),
        hashlib.sha256,
    ).digest()[:24]
    token = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return f"{candidate.provider}.{token}"


def _candidates(context, provider=None):
    character_ok = context.character is None or character_authorized(context)
    payload = {"context": context, "provider": provider, "character_ok": character_ok}
    collected = collect_dicts(collect_following, sender=FollowingCandidate, **payload)
    result = []
    for key, value in collected.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", key):
            continue
        if provider and key != provider:
            continue
        if not isinstance(value, (list, tuple)):
            continue
        for candidate in value:
            if (
                isinstance(candidate, FollowingCandidate)
                and candidate.provider == key
                and (candidate.scope == "account" or character_ok)
            ):
                result.append(candidate)
    return result


def list_following(context):
    """Return account rows and selected-character rows with safe references."""
    if not authorize_context(NoticeContext(context.account, session=context.session)):
        return {"account": [], "character": []}
    candidates = _candidates(context)
    ordered = sorted(
        candidates,
        key=lambda row: (row.scope, row.kind.casefold(), row.title.casefold(), repr(row.identity)),
    )
    rows = {"account": [], "character": []}
    for item in ordered:
        row = {"kind": _safe_text(item.kind), "title": _safe_text(item.title)}
        if item.remove:
            row["reference"] = reference(item, context)
        rows[item.scope].append(row)
    return rows


def _safe_text(value):
    return " ".join(str(value).splitlines()).strip()


def stop_following(context, token):
    """Stop one exact enrollment; return None for retryable source write failure."""
    match = _REF.fullmatch(token or "") if isinstance(token, str) and len(token) <= 49 else None
    if not match or not authorize_context(NoticeContext(context.account, session=context.session)):
        return False
    provider = match.group(1)
    if provider not in _PROVIDERS:
        return False
    candidates = _candidates(context, provider)
    found = [
        item
        for item in candidates
        if item.remove and hmac.compare_digest(reference(item, context), token)
    ]
    if len(found) != 1:
        return False
    try:
        return bool(found[0].remove(context))
    except Exception:
        return None
