"""Storage identity: uid prefix validation and resolution for Storage paths.

All stored objects live under a uid-keyed prefix (``users/{uid}/...`` or
``staging/{uid}/...``). Fails closed with :class:`StorageIdentityUnavailable`
whenever a valid Firebase uid cannot be established (never defaults to
placeholders like ``"unknown"``):

* :func:`owner_uid` — Firebase uid for ``Config.AUTHORIZED_USER_EMAIL``,
  memoized per process keyed by email for sessionless callers.
* :func:`request_uid` — verified session uid when present, else :func:`owner_uid`.
* :func:`require_uid` — validates non-empty single segment ≤ 128 chars, rejecting
  placeholders, whitespace, and control characters.

``config`` and ``firebase_admin.auth`` imports are lazy (no Firestore).
"""

from __future__ import annotations

import threading
from typing import Optional

from utils.logging_setup import log_unexpected

# A Firebase Auth uid is 1 to 128 characters.
MAX_UID_LENGTH = 128

# What a fallback idiom leaves in a path: the literal the routes used, and
# the strings a None or an undefined value turns into when formatted.
_PLACEHOLDERS = frozenset({"unknown", "none", "null", "undefined", "anonymous"})

UNAVAILABLE_MESSAGE = (
    "L'identité de stockage du cabinet n'a pas pu être établie : aucun "
    "fichier n'a été écrit. Réessayez dans un instant ; si le problème "
    "persiste, reconnectez-vous."
)
INVALID_UID_MESSAGE = (
    "Identité de stockage invalide : aucun fichier n'a été écrit. "
    "Reconnectez-vous, puis réessayez."
)


class StorageIdentityUnavailable(RuntimeError):
    """Fail-closed French error taking no arguments so internal causes never leak.

    Callers expose messages via :func:`public_message`, never ``str(exc)``,
    keeping ``__cause__`` strictly in logs.
    """

    _MESSAGE = UNAVAILABLE_MESSAGE

    def __init__(self) -> None:
        super().__init__(self._MESSAGE)


class InvalidStorageUid(StorageIdentityUnavailable):
    """A uid was supplied, and it cannot name a Storage prefix."""

    _MESSAGE = INVALID_UID_MESSAGE


def public_message(exc: StorageIdentityUnavailable) -> str:
    """Return a fixed French message by exception type (never reads exception data)."""
    if isinstance(exc, InvalidStorageUid):
        return INVALID_UID_MESSAGE
    return UNAVAILABLE_MESSAGE


_LOCK = threading.Lock()
# {normalized email: uid} — at most one entry: a new email replaces it.
_CACHE: dict[str, str] = {}


def require_uid(uid: object) -> str:
    """Return *uid* if it can name a Storage prefix; raise otherwise."""
    if not isinstance(uid, str) or not uid:
        raise InvalidStorageUid()
    if (
        len(uid) > MAX_UID_LENGTH
        or uid.lower() in _PLACEHOLDERS
        or uid in (".", "..")
        or "/" in uid
        or "\\" in uid
        or any(ch.isspace() or not ch.isprintable() for ch in uid)
    ):
        raise InvalidStorageUid()
    return uid


def _authorized_email() -> str:
    from config import Config  # lazy — see the module docstring

    return str(getattr(Config, "AUTHORIZED_USER_EMAIL", "") or "").strip().lower()


def owner_uid() -> str:
    """The authorized user's Firebase uid — memoized, never a fallback.

    Raises :class:`StorageIdentityUnavailable` when the email is not
    configured, the lookup fails, or it returns a uid :func:`require_uid`
    refuses. A failure is not cached: the next call retries the lookup.
    """
    try:
        email = _authorized_email()
    except Exception as exc:
        log_unexpected("storage identity: configuration unreadable")
        raise StorageIdentityUnavailable() from exc
    if not email:
        raise StorageIdentityUnavailable()
    with _LOCK:
        cached = _CACHE.get(email)
        if cached:
            return cached
        # The lookup runs under the lock on purpose: once per process, one
        # caller asks and the others wait for its answer rather than each
        # repeating it.
        try:
            from firebase_admin import auth as fb_auth  # lazy

            record = fb_auth.get_user_by_email(email)
            uid = getattr(record, "uid", None)
        except Exception as exc:
            # Never the email: the redaction filter would scrub it, but a
            # log line has no business carrying it in the first place.
            log_unexpected("storage identity: owner lookup failed")
            raise StorageIdentityUnavailable() from exc
        try:
            uid = require_uid(uid)
        except InvalidStorageUid as exc:
            log_unexpected(
                "storage identity: owner lookup returned no usable uid",
                exc_info=False,
            )
            raise StorageIdentityUnavailable() from exc
        _CACHE.clear()
        _CACHE[email] = uid
        return uid


def _session_uid() -> Optional[object]:
    try:
        from flask import has_request_context, session
    except Exception:  # pragma: no cover — Flask is a hard dependency
        return None
    if not has_request_context():
        return None
    return session.get("user_id")


def request_uid() -> str:
    """The uid the current request writes under.

    The session's when the request carries one — the uid ``auth.py``
    verified at sign-in, and the prefix every object this session uploaded
    already lives under — validated like any other; :func:`owner_uid`
    otherwise. A session uid that FAILS validation raises: it is never
    silently swapped for the owner's, which would split one session's
    uploads across two prefixes.
    """
    uid = _session_uid()
    if uid is None:
        return owner_uid()
    return require_uid(uid)


def _reset_cache() -> None:
    """Forget the memoized uid (tests)."""
    with _LOCK:
        _CACHE.clear()
