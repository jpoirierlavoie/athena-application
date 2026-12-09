"""Portal Flask app factory.

Registers only ``portail_bp`` (isolated from main-service routes). Sessions use
the distinct ``portail-secret-key`` and per-request authorization re-reads the
invitation document for instant revocation.
"""

import logging
import os
from datetime import timedelta
from urllib.parse import urlencode

from flask import Flask, g, jsonify, render_template, request, session
from flask_wtf.csrf import CSRFError, CSRFProtect

from client import limiter, portail_bp
from client.config import (
    PORTAIL_SESSION_HOURS,
    _prefetch_secrets,
    cf_origin_secret,
    firebase_api_key,
    portail_secret_key,
)
from client.i18n import COOKIE_NAME, VALID_LANGS, js_bundle, normalize_lang, tr
from client.security import init_portail_security

logger = logging.getLogger(__name__)

csrf = CSRFProtect()


def _init_firebase(app: Flask) -> None:
    """Initialize firebase_admin for verify_id_token + App Check.

    Guarded: locally without ADC the portal still boots — /session then
    degrades to the generic refusal instead of crashing the process.
    """
    try:
        import firebase_admin
        from firebase_admin import credentials

        if not firebase_admin._apps:
            firebase_admin.initialize_app(
                credentials.ApplicationDefault(),
                {"projectId": app.config.get("FIREBASE_PROJECT_ID", "")},
            )
    except Exception:
        logger.warning(
            "firebase_admin initialization failed — token verification "
            "will refuse every session until credentials exist",
            exc_info=True,
        )


def create_portail_app() -> Flask:
    _prefetch_secrets()
    athena_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder=os.path.join(athena_root, "static"),
    )

    origin = cf_origin_secret()
    app.config.update(
        SECRET_KEY=portail_secret_key(),
        CF_ORIGIN_SECRET=origin.value,
        CF_ORIGIN_SECRET_OFF=(origin.reason, origin.error_type),
        ENV=os.environ.get("ENV", "development"),
        # Distinct cookie name + key enforces hard session boundary with main service.
        SESSION_COOKIE_NAME="pa_portail",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("ENV") == "production",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=PORTAIL_SESSION_HOURS),
        # File bytes go straight from browser to GCS resumable uploads.
        MAX_CONTENT_LENGTH=1 * 1024 * 1024,
        # Large upload sessions may span > 1 h before finalization POST.
        WTF_CSRF_TIME_LIMIT=None,
        # Referrer-Policy: no-referrer omits the Referer header on HTTPS, which
        # would otherwise fail flask-wtf's strict referer check; CSRF remains
        # enforced by HttpOnly session token + SameSite=Lax.
        WTF_CSRF_SSL_STRICT=False,
        FIREBASE_PROJECT_ID=os.environ.get("FIREBASE_PROJECT_ID", ""),
        FIREBASE_APP_ID=os.environ.get("FIREBASE_APP_ID", ""),
        FIREBASE_API_KEY=firebase_api_key(),
        RECAPTCHA_ENTERPRISE_SITE_KEY=os.environ.get(
            "RECAPTCHA_ENTERPRISE_SITE_KEY", ""
        ),
        APPCHECK_DEBUG_TOKEN=os.environ.get("APPCHECK_DEBUG_TOKEN", ""),
    )

    # Tracing before logging so OTel middleware creates the active span first.
    from utils.tracing_setup import init_app as init_tracing
    from utils.logging_setup import init_app as init_logging

    init_tracing(app)
    init_logging(app)

    _init_firebase(app)

    @app.before_request
    def _resolve_lang():
        # Registered before init_portail_security so 401/403/429 edge errors match visitor lang.
        q_lang = normalize_lang(request.args.get("lang"))
        hdr_lang = normalize_lang(request.headers.get("X-Portail-Lang"))
        cookie_lang = normalize_lang(request.cookies.get(COOKIE_NAME))
        sess_lang = normalize_lang(session.get("lang"))
        if q_lang in VALID_LANGS:
            g.lang = q_lang
            g._explicit_lang = True
            g._persist_lang_cookie = q_lang
            if "inv_id" in session and session.get("lang") != q_lang:
                session["lang"] = q_lang
        elif hdr_lang in VALID_LANGS:
            g.lang = hdr_lang
            g._explicit_lang = True
            g._persist_lang_cookie = ""
        elif cookie_lang in VALID_LANGS:
            g.lang = cookie_lang
            g._explicit_lang = True
            g._persist_lang_cookie = ""
        elif sess_lang in VALID_LANGS:
            g.lang = sess_lang
            g._explicit_lang = False
            g._persist_lang_cookie = ""
        else:
            g.lang = "fr"
            g._explicit_lang = False
            g._persist_lang_cookie = ""

    @app.after_request
    def _persist_lang(response):
        lang_val = getattr(g, "_persist_lang_cookie", "")
        if lang_val in VALID_LANGS:
            response.set_cookie(
                COOKIE_NAME,
                lang_val,
                max_age=365 * 86400,
                httponly=True,
                samesite="Lax",
                secure=(
                    app.config.get("ENV") == "production"
                    or request.is_secure
                ),
            )
        return response

    init_portail_security(app)
    csrf.init_app(app)
    limiter.init_app(app)

    from client import routes  # noqa: F401 — routes attach to portail_bp

    app.register_blueprint(portail_bp)

    def _lang_switch_url(target_lang: str) -> str:
        lang_val = "en" if target_lang == "en" else "fr"
        pairs: list[tuple[str, str]] = []
        for k, vals in request.args.lists():
            if k == "lang":
                continue
            for v in vals:
                pairs.append((k, v))
        pairs.append(("lang", lang_val))
        qs = urlencode(pairs)
        path = request.path or "/"
        return f"{path}?{qs}" if qs else path

    @app.context_processor
    def _inject_firm() -> dict:
        # Read firm identity from os.environ (portail.yaml) so the portal never
        # touches the main service's default Firestore database.
        return {
            "firm_name": os.environ.get("FIRM_NAME", ""),
            "firm_phone": os.environ.get("FIRM_PHONE", ""),
            "lang": getattr(g, "lang", "fr"),
            "t": lambda key, **kw: tr(key, getattr(g, "lang", "fr"), **kw),
            "js_bundle": lambda page: js_bundle(page, getattr(g, "lang", "fr")),
            "lang_switch_url": _lang_switch_url,
        }

    def _api_or_page(message: str, code: int):
        if request.path.startswith("/api/") or request.path == "/session":
            return jsonify({"erreur": message}), code
        return render_template("erreur.html", message=message), code

    @app.errorhandler(404)
    def _not_found(e):
        return _api_or_page(tr("err_not_found", getattr(g, "lang", "fr")), 404)

    @app.errorhandler(413)
    def _too_large(e):
        return _api_or_page(tr("err_too_large", getattr(g, "lang", "fr")), 413)

    @app.errorhandler(CSRFError)
    def _csrf(e):
        return _api_or_page(tr("err_csrf", getattr(g, "lang", "fr")), 400)

    # Return JSON (never HTML) on fetch/session errors so client fetch() parses them cleanly.
    @app.errorhandler(401)
    def _unauthorized(e):
        return _api_or_page(
            tr("err_invalid_or_expired", getattr(g, "lang", "fr")), 401
        )

    @app.errorhandler(403)
    def _forbidden(e):
        return _api_or_page(
            tr("err_invalid_or_expired", getattr(g, "lang", "fr")), 403
        )

    @app.errorhandler(429)
    def _too_many(e):
        return _api_or_page(
            tr("err_too_many", getattr(g, "lang", "fr")), 429
        )

    @app.errorhandler(503)
    def _unavailable(e):
        return _api_or_page(
            tr("err_unavailable", getattr(g, "lang", "fr")), 503
        )

    @app.errorhandler(500)
    def _server_error(e):
        from utils.logging_setup import log_unexpected
        log_unexpected("portal unhandled exception", exc_info=True)
        return _api_or_page(tr("err_server", getattr(g, "lang", "fr")), 500)

    return app
