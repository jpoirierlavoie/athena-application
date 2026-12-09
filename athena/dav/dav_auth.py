"""HTTP Basic Authentication and per-process brute-force throttling for DAV.

Fail fast on oversized/malformed credentials, rate-limit failures per IP (429),
and cache bcrypt hits under an ephemeral per-process HMAC key (resets on restart).
"""

import functools
import hashlib
import hmac
import secrets
import threading
import time
from typing import Callable

import bcrypt
from flask import Response, request

from config import Config

_MAX_CREDENTIAL_LENGTH = 256
_MAX_FAILURES = 10
_FAILURE_WINDOW_SECONDS = 15 * 60
_MAX_TRACKED_IPS = 1000
_SUCCESS_CACHE_TTL_SECONDS = 5 * 60

# Ephemeral per-process MAC key prevents offline cracking of cached entries.
_CACHE_HMAC_KEY = secrets.token_bytes(32)

_lock = threading.Lock()
_failed_attempts: dict[str, list[float]] = {}
_success_cache: dict[bytes, float] = {}


def _client_ip() -> str:
    """Return the client IP, preferring Cloudflare's CF-Connecting-IP."""
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _credentials_digest(username: str, password: str) -> bytes:
    """Return keyed MAC binding username and password (resists offline cracking)."""
    return hmac.new(
        _CACHE_HMAC_KEY,
        f"{username}\x00{password}".encode("utf-8"),
        hashlib.sha256,
    ).digest()


def _is_rate_limited(ip: str) -> bool:
    """Return True when *ip* exceeded the failure budget within the window."""
    now = time.time()
    with _lock:
        attempts = [
            t
            for t in _failed_attempts.get(ip, [])
            if now - t < _FAILURE_WINDOW_SECONDS
        ]
        if attempts:
            _failed_attempts[ip] = attempts
        else:
            _failed_attempts.pop(ip, None)
        return len(attempts) >= _MAX_FAILURES


def _record_failure(ip: str) -> None:
    """Record a failed authentication attempt for *ip* (bounded store)."""
    now = time.time()
    with _lock:
        _failed_attempts.setdefault(ip, []).append(now)
        if len(_failed_attempts) > _MAX_TRACKED_IPS:
            by_recency = sorted(
                _failed_attempts, key=lambda k: max(_failed_attempts[k])
            )
            for key in by_recency[: len(_failed_attempts) - _MAX_TRACKED_IPS]:
                del _failed_attempts[key]


def _check_success_cache(username: str, password: str) -> bool:
    """Return True when these credentials were bcrypt-verified recently."""
    now = time.time()
    digest = _credentials_digest(username, password)
    with _lock:
        for cached, expiry in list(_success_cache.items()):
            if expiry <= now:
                del _success_cache[cached]
                continue
            if hmac.compare_digest(cached, digest):
                return True
    return False


def _record_success(ip: str, username: str, password: str) -> None:
    """Reset the IP's failure count and cache the verified credentials."""
    now = time.time()
    digest = _credentials_digest(username, password)
    with _lock:
        _failed_attempts.pop(ip, None)
        for cached in [d for d, exp in _success_cache.items() if exp <= now]:
            del _success_cache[cached]
        if digest not in _success_cache and len(_success_cache) >= _MAX_TRACKED_IPS:
            oldest = min(_success_cache, key=_success_cache.get)
            del _success_cache[oldest]
        _success_cache[digest] = now + _SUCCESS_CACHE_TTL_SECONDS


def _check_credentials(username: str, password: str) -> bool:
    """Verify DAV credentials against configured username and bcrypt hash."""
    if not Config.DAV_USERNAME or not Config.DAV_PASSWORD_HASH:
        return False
    user_ok = hmac.compare_digest(
        username.encode("utf-8"),
        Config.DAV_USERNAME.encode("utf-8"),
    )
    try:
        pw_ok = bcrypt.checkpw(
            password.encode("utf-8"),
            Config.DAV_PASSWORD_HASH.encode("utf-8"),
        )
    except Exception:
        return False
    return user_ok and pw_ok


def _unauthorized_response() -> Response:
    """Return a 401 response with WWW-Authenticate header."""
    resp = Response(
        "Unauthorized",
        status=401,
        content_type="text/plain; charset=utf-8",
    )
    resp.headers["WWW-Authenticate"] = 'Basic realm="Pallas Athena"'
    return resp


def _too_many_requests_response() -> Response:
    """Return a 429 response with a Retry-After header."""
    resp = Response(
        "Trop de tentatives. Réessayez plus tard.",
        status=429,
        content_type="text/plain; charset=utf-8",
    )
    resp.headers["Retry-After"] = str(_FAILURE_WINDOW_SECONDS)
    return resp


def dav_auth_required(f: Callable) -> Callable:
    """Decorator: require valid HTTP Basic Auth on every DAV request."""

    @functools.wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not auth.username or not auth.password:
            return _unauthorized_response()
        if (
            len(auth.username) > _MAX_CREDENTIAL_LENGTH
            or len(auth.password) > _MAX_CREDENTIAL_LENGTH
        ):
            return _unauthorized_response()

        ip = _client_ip()
        if _is_rate_limited(ip):
            return _too_many_requests_response()

        if _check_success_cache(auth.username, auth.password):
            return f(*args, **kwargs)

        if not _check_credentials(auth.username, auth.password):
            _record_failure(ip)
            return _unauthorized_response()

        _record_success(ip, auth.username, auth.password)
        return f(*args, **kwargs)

    return decorated
