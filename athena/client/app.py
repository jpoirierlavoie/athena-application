"""Portal Flask app factory (spec L1 §2.1, §6).

Registers ONLY the portal blueprint — isolation by construction from the
main service, pinned by tests/test_portail_app.py. Sessions ride Flask's
signed cookie under the DISTINCT ``portail-secret-key``; per-request
authorization comes from re-reading the invitation document (routes.py),
which is what makes revocation instantaneous.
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
        # Same static tree as the main service (vendored assets, compiled
        # Tailwind, icons). In production App Engine's static handlers in
        # portail.yaml serve /static/* directly; this is the dev fallback.
        static_folder=os.path.join(athena_root, "static"),
    )

    origin = cf_origin_secret()
    app.config.update(
        SECRET_KEY=portail_secret_key(),
        # Layer 2 of the edge defence (client/security.enforce_edge). Empty =
        # off, the reason kept for the one warning logged per process.
        CF_ORIGIN_SECRET=origin.value,
        CF_ORIGIN_SECRET_OFF=(origin.reason, origin.error_type),
        ENV=os.environ.get("ENV", "development"),
        # Distinct cookie name + key = hard session boundary with the main
        # service (spec §6.4).
        SESSION_COOKIE_NAME="pa_portail",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("ENV") == "production",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=PORTAIL_SESSION_HOURS),
        # JSON APIs only — file bytes go from the browser STRAIGHT to the
        # GCS resumable session, never through this service.
        MAX_CONTENT_LENGTH=1 * 1024 * 1024,
        # The documents page can legitimately sit open for hours while
        # large files upload; flask-wtf's default 1 h token lifetime would
        # break the finalization POST. Tokens stay valid for the session.
        WTF_CSRF_TIME_LIMIT=None,
        # The portal deliberately sends Referrer-Policy: no-referrer (spec
        # §10 — a sign-in link must never leak through a Referer). But
        # flask-wtf's SSL-strict CSRF check REQUIRES a Referer on HTTPS and
        # 400s ("Session invalide") when it is absent — which no-referrer
        # guarantees. Disable that referer check; CSRF stays fully enforced
        # by the session-token match (HttpOnly cookie, unreadable by JS) plus
        # SameSite=Lax, which is the modern defense. The main service keeps
        # the referer check because its policy still emits a same-origin
        # Referer. (Invisible to the HTTP test client — is_secure is False
        # there, so the strict check never runs; only production HTTPS trips
        # it. Pinned by tests/test_portail_app.py with an https-simulated
        # request.)
        WTF_CSRF_SSL_STRICT=False,
        FIREBASE_PROJECT_ID=os.environ.get("FIREBASE_PROJECT_ID", ""),
        FIREBASE_APP_ID=os.environ.get("FIREBASE_APP_ID", ""),
        FIREBASE_API_KEY=firebase_api_key(),
        RECAPTCHA_ENTERPRISE_SITE_KEY=os.environ.get(
            "RECAPTCHA_ENTERPRISE_SITE_KEY", ""
        ),
        APPCHECK_DEBUG_TOKEN=os.environ.get("APPCHECK_DEBUG_TOKEN", ""),
    )

    # Observability — same order as the main factory: the OTel middleware
    # wraps WSGI first, then logging binds the trace field.
    from utils.tracing_setup import init_app as init_tracing
    from utils.logging_setup import init_app as init_logging

    init_tracing(app)
    init_logging(app)

    _init_firebase(app)

    @app.before_request
    def _resolve_lang():
        # Registered BEFORE init_portail_security so 401/403/429 edge refusals
        # already speak the visitor's active language.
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
        # DELIBERATELY os.environ, and NOT the settings/cabinet singleton
        # that the main service now edits (models/settings.py).
        #
        # This process may not import `models` (models/__init__.py builds a
        # Firestore client for the DEFAULT database at import) and its
        # service account holds `datastore.viewer` scoped to the « portail »
        # named database only — so the singleton is structurally
        # unreachable from here. Granting the default database to a PUBLIC,
        # partly-unauthenticated service for a footer name would invert the
        # least-privilege design the whole L1 spec rests on.
        #
        # CONSEQUENCE, stated on the settings page itself: editing the firm
        # profile updates the application, the letterhead, the gabarits and
        # both invitation emails (sent by the MAIN service) — but not the
        # portal footer, nor the consent clause in ouverture.html that names
        # the entity collecting the client's personal information. Those
        # follow portail.yaml and change on a deploy. Pinning the consent
        # wording to a version-controlled artifact is arguably the correct
        # answer for a legal record rather than a limitation.
        return {
            "firm_name": os.environ.get("FIRM_NAME", ""),
            "firm_phone": os.environ.get("FIRM_PHONE", ""),
            "lang": getattr(g, "lang", "fr"),
            "t": lambda key, **kw: tr(key, getattr(g, "lang", "fr"), **kw),
            "js_bundle": lambda page: js_bundle(page, getattr(g, "lang", "fr")),
            "lang_switch_url": _lang_switch_url,
        }

    # ── Error handlers (localized FR/EN, JSON on /api/*) ─────────────────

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

    # 401/403/429/503 previously fell through to Werkzeug's HTML body, so the
    # portal's fetch() got un-parseable HTML, `rep.json()` threw, and the
    # client was shown a message that did not match what happened (the renvoi
    # form even reported SUCCESS on a refusal). The wording stays generic —
    # what changes is that the browser can read a status at all.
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
