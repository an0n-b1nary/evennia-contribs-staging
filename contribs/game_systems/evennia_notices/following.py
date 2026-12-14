# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""A read-only projection and exact, source-owned stop actions for follows."""

import base64
import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, router, transaction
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
_ACCOUNT_ONLY_PROVIDERS = set()
_MAX_DB_ID = (1 << 63) - 1
_PROVIDER_FAILED = object()
PARTIAL_RESULTS_MESSAGE = (
    "Some Following sources are temporarily unavailable; results may be incomplete. "
    "Please try again shortly."
)
logger = logging.getLogger("evennia")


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


def register_provider(provider, receiver, dispatch_uid, *, account_only=False):
    """Register one validated disjoint collector provider."""
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", provider):
        raise ValueError("Invalid Following provider name")
    if type(account_only) is not bool:
        raise ValueError("Following account-only flag must be boolean")
    _PROVIDERS.add(provider)
    if account_only:
        _ACCOUNT_ONLY_PROVIDERS.add(provider)
    else:
        _ACCOUNT_ONLY_PROVIDERS.discard(provider)

    def collect(sender, **kwargs):
        requested = kwargs.get("provider")
        if requested and requested != provider:
            return {}
        try:
            response = receiver(sender=sender, **kwargs)
        except Exception:
            logger.exception("Following provider %s failed; preserving other source rows", provider)
            return {provider: _PROVIDER_FAILED}
        if response is not None and not isinstance(response, dict):
            logger.error(
                "Following provider %s returned %s instead of a mapping",
                provider,
                type(response).__name__,
            )
            return {provider: _PROVIDER_FAILED}
        return response

    collect_following.connect(collect, dispatch_uid=dispatch_uid, weak=False)


def _alias(obj):
    return obj._state.db or DEFAULT_DB_ALIAS


def _same_identity(first, second):
    return (
        first is not None
        and second is not None
        and first.pk == second.pk
        and _alias(first) == _alias(second)
    )


def _persisted_roster(account, using, *, strict=False):
    """Read one account's stored playable list without its mutable handler."""
    if router.db_for_read(ObjectDB) != using:
        return []
    try:
        with transaction.atomic(using=using):
            matches = next(
                playable_accounts(AccountDB.objects.using(using).filter(pk=account.pk)), None
            )
            if not matches or not isinstance(matches, tuple) or matches[0] != account.pk:
                return []
            return [
                char
                for char in matches[1]
                if isinstance(char, ObjectDB)
                and char.pk
                and _alias(char) == using
                and not is_guest(char)
            ]
    except Exception:
        if strict:
            raise
        return []


def _character_for(account, selected, using, roster=None):
    if isinstance(selected, bool):
        return None
    if isinstance(selected, int):
        pk = selected
    elif isinstance(selected, str) and selected.isascii() and selected.isdigit():
        try:
            pk = int(selected)
        except (ValueError, OverflowError):
            return None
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
    if not using or not account_authorized(NoticeContext(account)):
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
    if not using or not account_authorized(NoticeContext(account, session=session)):
        raise ValueError("Following is unavailable.")
    roster = _persisted_roster(account, using)
    if character is not None and not any(_same_identity(character, item) for item in roster):
        character = None
    return NoticeContext(account, character, session), roster


def account_authorized(context):
    """Authorize one account and exact session account, including database alias."""
    if (
        not isinstance(context, NoticeContext)
        or not isinstance(context.account, AccountDB)
        or not context.account.pk
        or is_guest(context.account)
        or not authorize_context(NoticeContext(context.account))
    ):
        return False
    if context.session is None:
        return True
    try:
        session_account = context.session.get_account()
        return isinstance(session_account, AccountDB) and _same_identity(
            context.account, session_account
        )
    except Exception:
        return False


def character_authorized(context, *, strict=False):
    """Check the same exact account, alias, session and persisted roster boundary."""
    if (
        not isinstance(context, NoticeContext)
        or not isinstance(context.character, ObjectDB)
        or context.character is None
    ):
        return False
    account, character = context.account, context.character
    using = _alias(account)
    if not account_authorized(context):
        return False
    if _alias(character) != using or router.db_for_read(ObjectDB) != using:
        return False
    if context.session is not None and not _same_identity(context.session.get_puppet(), character):
        return False
    return any(
        _same_identity(character, item) for item in _persisted_roster(account, using, strict=strict)
    )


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


def _valid_candidate(candidate, provider, context, character_ok):
    """Validate one provider's typed row before it reaches presentation or signing."""
    if (
        not isinstance(provider, str)
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", provider)
        or not isinstance(candidate, FollowingCandidate)
        or candidate.provider != provider
        or not isinstance(candidate.scope, str)
        or candidate.scope not in {"account", "character"}
        or not isinstance(candidate.kind, str)
        or not candidate.kind.strip()
        or len(candidate.kind) > 128
        or not isinstance(candidate.title, str)
        or len(candidate.title) > 2048
        or isinstance(candidate.owner_id, bool)
        or not isinstance(candidate.owner_id, int)
        or candidate.owner_id <= 0
        or not isinstance(candidate.identity, tuple)
        or not 1 <= len(candidate.identity) <= 8
        or (candidate.remove is not None and not callable(candidate.remove))
    ):
        return False
    owner_id = (
        context.account.pk
        if candidate.scope == "account"
        else getattr(context.character, "pk", None)
    )
    if owner_id is None or candidate.owner_id != owner_id:
        return False
    if candidate.scope == "character" and (not context.character or not character_ok):
        return False
    for value in candidate.identity:
        if value is None:
            continue
        if type(value) is int and 0 <= value <= _MAX_DB_ID:
            continue
        if isinstance(value, str) and len(value) <= 2048:
            continue
        return False
    return True


def _candidates(
    context,
    provider=None,
    *,
    strict_scope=False,
    authorize_character=True,
    failures=None,
):
    character_ok = (
        authorize_character
        and context.character is not None
        and character_authorized(context, strict=strict_scope)
    )
    payload = {"context": context, "provider": provider, "character_ok": character_ok}
    collected = collect_dicts(collect_following, sender=FollowingCandidate, **payload)
    result = []
    for key, value in collected.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", key):
            continue
        if provider and key != provider:
            continue
        if value is _PROVIDER_FAILED:
            if failures is not None:
                failures.add(key)
            continue
        if not isinstance(value, (list, tuple)):
            continue
        for candidate in value:
            try:
                if _valid_candidate(candidate, key, context, character_ok):
                    result.append(candidate)
            except Exception:
                # A malformed source row must not take down another provider's rows.
                continue
    return result


def list_following(context):
    """Return account rows and selected-character rows with safe references."""
    if not account_authorized(context):
        return {"account": [], "character": [], "partial": False}
    failures = set()
    candidates = _candidates(context, failures=failures)
    ordered = sorted(
        candidates,
        key=lambda row: (row.scope, row.kind.casefold(), row.title.casefold(), repr(row.identity)),
    )
    rows = {"account": [], "character": [], "partial": bool(failures)}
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
    if not match or not account_authorized(context):
        return False
    provider = match.group(1)
    if provider not in _PROVIDERS:
        return False
    account_only = provider in _ACCOUNT_ONLY_PROVIDERS
    failures = set()
    try:
        candidates = _candidates(
            context,
            provider,
            strict_scope=not account_only,
            authorize_character=not account_only,
            failures=failures,
        )
    except Exception:
        return None
    if provider in failures:
        return None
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
