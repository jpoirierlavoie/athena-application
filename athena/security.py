"""Security middleware: headers, CSRF, rate limiting, input sanitization, App Check."""

import hmac
import re
import secrets
from typing import NoReturn, Optional
from urllib.parse import urlparse

from flask import Flask, Response, abort, current_app, g, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect

from utils.logging_setup import sanitize_log_value

csrf = CSRFProtect()


def _client_ip() -> str:
    """Rate-limit key using CF-Connecting-IP (trustworthy only behind Cloudflare)."""
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip.split(",")[0].strip()
    return get_remote_address()


limiter = Limiter(
    key_func=_client_ip,
    default_limits=[],
    storage_uri="memory://",
)


# Enforced CSP: per-request nonce authorizes inline scripts (Alpine needs 'unsafe-eval';
# reCAPTCHA needs style 'unsafe-inline'; Cloudflare Web Analytics is deliberately excluded).
_CSP_TAIL = (
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https://*.googleapis.com https://storage.googleapis.com; "
    "connect-src 'self' https://*.googleapis.com "
    "https://identitytoolkit.googleapis.com https://storage.googleapis.com "
    "https://content-firebaseappcheck.googleapis.com "
    "https://www.google.com https://recaptchaenterprise.googleapis.com; "
    "font-src 'self'; "
    "frame-src https://*.firebaseapp.com https://storage.googleapis.com blob: "
    "https://www.google.com https://recaptcha.google.com; "
    "base-uri 'self'; form-action {form_action}; frame-ancestors 'none'; "
    "object-src 'none'; report-uri /csp-report"
)

# form-action governs the full redirect chain, so OAuth consent widens it for claude.ai callbacks.
_FORM_ACTION_DEFAULT = "'self'"
# Must stay a superset of mcp.ALLOWED_REDIRECT_URIS.
_FORM_ACTION_OAUTH = "'self' https://claude.ai https://claude.com"
_FORM_ACTION_OAUTH_DEV = (
    f"{_FORM_ACTION_OAUTH} http://localhost:* http://127.0.0.1:*"
)
_OAUTH_CONSENT_PATH = "/oauth/authorize"


def csp_nonce() -> str:
    """Return this request's CSP script nonce (cached on ``g``)."""
    nonce = getattr(g, "_csp_nonce", None)
    if nonce is None:
        nonce = secrets.token_urlsafe(16)
        g._csp_nonce = nonce
    return nonce


def build_csp(nonce: str, form_action: str = _FORM_ACTION_DEFAULT) -> str:
    """Assemble the enforced CSP header with per-request script nonce."""
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}' 'unsafe-eval' "
        "https://www.gstatic.com https://apis.google.com https://www.google.com; "
        + _CSP_TAIL.format(form_action=form_action)
    )


def _form_action_for(path: str) -> str:
    if path != _OAUTH_CONSENT_PATH:
        return _FORM_ACTION_DEFAULT
    if current_app.config.get("ENV") == "production":
        return _FORM_ACTION_OAUTH
    return _FORM_ACTION_OAUTH_DEV


def _add_security_headers(response: Response) -> Response:
    h = response.headers
    h["Content-Security-Policy"] = build_csp(
        csp_nonce(), _form_action_for(request.path)
    )
    h["Strict-Transport-Security"] = (
        "max-age=63072000; includeSubDomains; preload"
    )
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "strict-origin-when-cross-origin"
    h["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    # Public SEP-2127 discovery card sets its own Cache-Control.
    if not (
        request.path == "/mcp/server-card"
        and response.status_code in (200, 204)
    ):
        h["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        h["Pragma"] = "no-cache"
    _add_early_hints(response)
    return response


# Early Hints (Cloudflare HTTP 103); hashed filenames must match DEPLOYMENT.md §15.
_EARLY_HINTS_BASE = (
    "</static/vendor/app.62dae42f.css>; rel=preload; as=style",
    # Font preloads require `crossorigin` or browsers fetch them twice.
    '</static/vendor/noto-sans-v42-latin-wght.woff2>; rel=preload; as=font; type="font/woff2"; crossorigin',
    '</static/vendor/material-symbols-outlined-v387-3a6b1e1d.woff2>; rel=preload; as=font; type="font/woff2"; crossorigin',
    "</static/vendor/htmx-2.0.4.min.js>; rel=preload; as=script",
    "</static/vendor/alpinejs-3.15.12.min.js>; rel=preload; as=script",
)
_EARLY_HINTS_APPCHECK = (
    "</static/vendor/firebase-app-compat-10.12.2.js>; rel=preload; as=script",
    "</static/vendor/firebase-app-check-compat-10.12.2.js>; rel=preload; as=script",
    "</static/vendor/appcheck-boot.fee929af.js>; rel=preload; as=script",
    "<https://www.gstatic.com>; rel=preconnect",
    "<https://www.google.com>; rel=preconnect",
)
_EARLY_HINTS_LOGIN = (
    "</static/vendor/app.62dae42f.css>; rel=preload; as=style",
    '</static/vendor/noto-sans-v42-latin-wght.woff2>; rel=preload; as=font; type="font/woff2"; crossorigin',
    '</static/vendor/material-symbols-outlined-v387-3a6b1e1d.woff2>; rel=preload; as=font; type="font/woff2"; crossorigin',
    "</static/vendor/alpinejs-3.15.12.min.js>; rel=preload; as=script",
    "</static/vendor/firebase-app-compat-10.12.2.js>; rel=preload; as=script",
    "</static/vendor/firebase-auth-compat-10.12.2.js>; rel=preload; as=script",
    "</static/vendor/firebase-app-check-compat-10.12.2.js>; rel=preload; as=script",
    "<https://www.gstatic.com>; rel=preconnect",
    "<https://www.google.com>; rel=preconnect",
)


def _add_early_hints(response: Response) -> None:
    """Attach Link preload headers to full-page HTML GET responses."""
    if request.method != "GET" or response.status_code != 200:
        return
    if request.headers.get("HX-Request"):
        return
    if (
        request.path.startswith("/dav/")
        or request.path.startswith("/_ah/")
        or request.path == "/offline"
    ):
        return
    if not (response.content_type or "").startswith("text/html"):
        return
    if request.path == "/auth/login":
        hints = list(_EARLY_HINTS_LOGIN)
    else:
        hints = list(_EARLY_HINTS_BASE)
        if current_app.config.get("RECAPTCHA_ENTERPRISE_SITE_KEY"):
            hints.extend(_EARLY_HINTS_APPCHECK)
    response.headers["Link"] = ", ".join(hints)


UPLOAD_PATHS: tuple[str, ...] = ()
_DAV_MAX_BODY = 5 * 1024 * 1024
_TEMPLATE_UPLOAD_MAX = 10 * 1024 * 1024
_TEMPLATE_RESERVED_SEGMENTS = {
    "new", "generer", "dossier-search", "partie-search", "aide"}
_DEFAULT_MAX_BODY = 1 * 1024 * 1024


def _is_template_upload_path(path: str) -> bool:
    """True for /gabarits/ (create) and /gabarits/<id> (file replacement)."""
    parts = path.rstrip("/").split("/")
    if parts[:2] != ["", "gabarits"]:
        return False
    if len(parts) == 2:
        return True
    return len(parts) == 3 and parts[2] not in _TEMPLATE_RESERVED_SEGMENTS


def _refuse_too_large(kind: str, limit: int) -> NoReturn:
    """Log ``request_too_large`` (IDs/caps only, no PII/body) and abort 413."""
    from utils.logging_setup import log_security_event

    log_security_event(
        "request_too_large",
        "warning",
        kind=kind,
        limit=limit,
        content_length=request.content_length,
        endpoint=sanitize_log_value(request.endpoint or ""),
    )
    abort(413)


def _enforce_request_size() -> Optional[Response]:
    if request.path.startswith("/dav/") or request.path.startswith("/.well-known/"):
        if request.content_length and request.content_length > _DAV_MAX_BODY:
            _refuse_too_large("dav", _DAV_MAX_BODY)
        return None
    if (
        request.content_length
        and request.method == "POST"
        and _is_template_upload_path(request.path)
    ):
        if request.content_length > _TEMPLATE_UPLOAD_MAX:
            _refuse_too_large("gabarit", _TEMPLATE_UPLOAD_MAX)
        return None
    if request.content_length and request.path not in UPLOAD_PATHS:
        if request.content_length > _DEFAULT_MAX_BODY:
            _refuse_too_large("defaut", _DEFAULT_MAX_BODY)
    return None


def is_appengine_internal_request() -> bool:
    """True for App Engine internal Cloud Tasks/cron requests on /taches/ or /_ah/.

    App Engine strips ``X-AppEngine-*`` headers from all external traffic.
    """
    if not (request.path.startswith("/taches/") or request.path.startswith("/_ah/")):
        return False
    return bool(
        request.headers.get("X-AppEngine-QueueName")
        or request.headers.get("X-Appengine-Cron")
    )


_WARNED_ONCE: set[str] = set()


def _enforce_origin_secret() -> Optional[Response]:
    """Reject requests missing Cloudflare's ``X-Origin-Auth`` header (fail-open if unset)."""
    secret = current_app.config.get("CF_ORIGIN_SECRET", "")
    if not secret:
        if (
            current_app.config.get("ENV") == "production"
            and "origin_secret_disabled" not in _WARNED_ONCE
        ):
            _WARNED_ONCE.add("origin_secret_disabled")
            from utils.logging_setup import log_security_event

            log_security_event(
                "origin_secret_disabled",
                "warning",
                reason="cf_origin_secret_unset",
            )
        return None
    if request.path.startswith("/_ah/"):
        return None
    if is_appengine_internal_request():
        return None
    supplied = request.headers.get("X-Origin-Auth", "")
    # Compare as UTF-8 bytes because hmac.compare_digest rejects non-ASCII str.
    if not hmac.compare_digest(supplied.encode("utf-8"), secret.encode("utf-8")):
        abort(403)
    return None


# Linear regex (CWE-1333 / CodeQL ``py/polynomial-redos``); exported as TAG_RE so
# write callers can detect what sanitize() would strip and refuse instead.
_TAG_RE = re.compile(r"<[^<>]*>")
TAG_RE = _TAG_RE


def sanitize(value: str, max_length: int = 1000) -> str:
    """Truncate to ``max_length`` and strip HTML tags (linear, CWE-1333)."""
    cleaned = _TAG_RE.sub("", value[:max_length])
    return cleaned[:max_length]


# Linear C0/DEL/C1 class (CWE-1333).
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def safe_internal_redirect(target: Optional[str], fallback: str) -> str:
    """Return *target* if same-origin internal path without control chars, else *fallback*.

    CodeQL url-redirection barrier matches this function name; do not rename or wrap.
    """
    if not isinstance(target, str):
        return fallback
    candidate = target.strip()
    if not candidate:
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//"):
        _log_redirect_rejection("not_internal_path")
        return fallback
    if "\\" in candidate:
        _log_redirect_rejection("backslash_in_path")
        return fallback
    # urlparse strips tab/CR/LF as browsers do, catching disguised protocol-relative hosts.
    try:
        parsed = urlparse(candidate)
    except ValueError:
        _log_redirect_rejection("scheme_or_netloc_present")
        return fallback
    if parsed.scheme or parsed.netloc:
        _log_redirect_rejection("scheme_or_netloc_present")
        return fallback
    if _CONTROL_CHARACTER_RE.search(candidate):
        _log_redirect_rejection("control_character")
        return fallback
    return candidate


def _log_redirect_rejection(reason: str) -> None:
    try:
        from utils.logging_setup import log_security_event

        log_security_event("redirect_rejected", "warning", reason=reason)
    except Exception:  # pragma: no cover — logging must never break the request
        pass


_APPCHECK_EXEMPT_PREFIXES = (
    "/static/",
    "/dav/",
    "/.well-known/",
    "/auth/",
    "/mcp/",
)


def _verify_app_check() -> Optional[Response]:
    """Verify Firebase App Check token on non-exempt HTMX requests."""
    # Check before the HX-Request gate so unexercised prod instances warn if unconfigured.
    if not current_app.config.get("RECAPTCHA_ENTERPRISE_SITE_KEY"):
        if (
            current_app.config.get("ENV") == "production"
            and "appcheck_disabled" not in _WARNED_ONCE
        ):
            _WARNED_ONCE.add("appcheck_disabled")
            from utils.logging_setup import log_security_event

            log_security_event(
                "appcheck_disabled",
                "warning",
                reason="recaptcha_site_key_unset",
            )
        return None

    if not request.headers.get("HX-Request"):
        return None

    if request.path == "/mcp":
        return None
    for prefix in _APPCHECK_EXEMPT_PREFIXES:
        if request.path.startswith(prefix):
            return None

    from utils.logging_setup import log_security_event

    token = request.headers.get("X-Firebase-AppCheck")
    if not token:
        log_security_event(
            "appcheck_failure",
            "warning",
            reason="token_missing",
            path=sanitize_log_value(request.path),
        )
        abort(401)

    try:
        from firebase_admin import app_check as firebase_app_check
        firebase_app_check.verify_token(token)
    except Exception as exc:
        # Log class names only: pyjwt embeds unverified token header data in str(exc).
        cause = exc.__cause__
        log_security_event(
            "appcheck_failure",
            "warning",
            reason="verification_failed",
            error_type=type(exc).__name__,
            **({"cause_type": type(cause).__name__} if cause is not None else {}),
            path=sanitize_log_value(request.path),
        )
        abort(401)

    return None


def init_security(app: Flask) -> None:
    """Register security guards, CSRF, rate limiter, headers, and CSP nonce."""
    # Register edge guards before csrf/limiter so unauthenticated traffic fails
    # before consuming rate-limit buckets on spoofable headers.
    app.before_request(_enforce_origin_secret)
    app.before_request(_enforce_request_size)
    app.before_request(_verify_app_check)
    csrf.init_app(app)
    limiter.init_app(app)
    app.after_request(_add_security_headers)

    @app.context_processor
    def _inject_csp_nonce() -> dict:
        return {"csp_nonce": csp_nonce()}
