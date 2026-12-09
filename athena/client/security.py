"""Portal-service security surface: CSP, headers, App Check, and edge origin guard.

Kept separate from main-service ``security.py`` so the portal imports no
main-service ``models``, ``config``, or ``security``.
"""

import hmac
import secrets
from typing import Optional

from flask import Flask, Response, abort, current_app, g, request

from utils.logging_setup import log_security_event, sanitize_log_value


def csp_nonce() -> str:
    nonce = getattr(g, "_csp_nonce", None)
    if nonce is None:
        nonce = secrets.token_urlsafe(16)
        g._csp_nonce = nonce
    return nonce


def build_csp(nonce: str, appcheck: bool) -> str:
    """Assemble portal CSP (no 'unsafe-eval'; reCAPTCHA origins added when App Check is on)."""
    script_src = f"'self' 'nonce-{nonce}'"
    connect_src = (
        "'self' https://identitytoolkit.googleapis.com "
        "https://securetoken.googleapis.com https://storage.googleapis.com"
    )
    style_src = "'self'"
    frame_src = "'none'"
    if appcheck:
        script_src += " https://www.gstatic.com https://www.google.com"
        connect_src += (
            " https://content-firebaseappcheck.googleapis.com"
            " https://www.google.com"
        )
        style_src = "'self' 'unsafe-inline'"
        frame_src = "https://www.google.com https://recaptcha.google.com"
    return (
        "default-src 'self'; "
        f"script-src {script_src}; "
        f"connect-src {connect_src}; "
        "img-src 'self' data:; "
        f"style-src {style_src}; "
        f"frame-src {frame_src}; "
        "frame-ancestors 'none'; "
        "form-action 'self'; "
        "base-uri 'self'; "
        "object-src 'none'"
    )


def add_security_headers(response: Response) -> Response:
    h = response.headers
    h["Content-Security-Policy"] = build_csp(
        csp_nonce(),
        bool(current_app.config.get("RECAPTCHA_ENTERPRISE_SITE_KEY")),
    )
    h["Strict-Transport-Security"] = (
        "max-age=63072000; includeSubDomains; preload"
    )
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    # Prevent sign-in links from leaking through Referer headers.
    h["Referrer-Policy"] = "no-referrer"
    h["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    h["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    h["Pragma"] = "no-cache"
    return response


_WARNED_ONCE: set[str] = set()


def verify_app_check() -> Optional[Response]:
    """Fail-open App Check verification on portal POSTs except ``creer_session``.

    ``creer_session`` runs after the single-use email-link oobCode is already
    spent; it enforces its own Firebase token + ``portail`` claim + active
    invitation + email match behind 10/min rate limiting.
    """
    if request.method != "POST":
        return None

    if request.endpoint == "portail.creer_session":
        return None

    if not current_app.config.get("RECAPTCHA_ENTERPRISE_SITE_KEY"):
        if (
            current_app.config.get("ENV") == "production"
            and "appcheck_disabled" not in _WARNED_ONCE
        ):
            _WARNED_ONCE.add("appcheck_disabled")
            log_security_event(
                "appcheck_disabled",
                "warning",
                reason="recaptcha_site_key_unset",
            )
        return None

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
        # Log error classes only: pyjwt embeds unverified header data in str(exc).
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


def _is_appengine_internal_request() -> bool:
    """True for App Engine internal Cloud Tasks/cron dispatches on /taches/ or /_ah/."""
    if not (request.path.startswith("/taches/") or request.path.startswith("/_ah/")):
        return False
    return bool(
        request.headers.get("X-AppEngine-QueueName")
        or request.headers.get("X-Appengine-Cron")
    )


def enforce_edge() -> Optional[Response]:
    """Enforce direct-to-appspot blocking and ``X-Origin-Auth`` (fail-open if unset)."""
    if request.path.startswith("/_ah/") or _is_appengine_internal_request():
        return None
    host = request.host.split(":", 1)[0].lower().rstrip(".")
    if host == "appspot.com" or host.endswith(".appspot.com"):
        log_security_event(
            "appspot_blocked",
            "warning",
            service="portail",
            endpoint=sanitize_log_value(request.endpoint or ""),
        )
        abort(403)
    secret = current_app.config.get("CF_ORIGIN_SECRET", "")
    if not secret:
        if (
            current_app.config.get("ENV") == "production"
            and "origin_secret_disabled" not in _WARNED_ONCE
        ):
            _WARNED_ONCE.add("origin_secret_disabled")
            reason, error_type = current_app.config.get(
                "CF_ORIGIN_SECRET_OFF", ("cf_origin_secret_unset", ""))
            log_security_event(
                "origin_secret_disabled", "warning",
                reason=reason or "cf_origin_secret_unset",
                **({"error_type": error_type} if error_type else {}),
            )
        return None
    supplied = request.headers.get("X-Origin-Auth", "")
    # Compare as UTF-8 bytes because hmac.compare_digest rejects non-ASCII str.
    if not hmac.compare_digest(supplied.encode("utf-8"), secret.encode("utf-8")):
        abort(403)
    return None


def init_portail_security(app: Flask) -> None:
    # Register edge guards first so unauthenticated traffic is rejected before
    # Flask-Limiter consumes buckets on spoofable headers, CSRF, or App Check.
    app.before_request(enforce_edge)
    app.before_request(verify_app_check)
    app.after_request(add_security_headers)

    @app.context_processor
    def _inject_nonce() -> dict:
        return {"csp_nonce": csp_nonce()}
