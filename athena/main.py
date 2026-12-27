"""Flask application factory and WSGI entrypoint for Pallas Athena."""

import os
import sys
import logging
from datetime import timedelta

# Ensure athena/ is on sys.path both locally and on App Engine (/srv/).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Bootstrap minimal logging before utils.logging_setup.init_app runs inside create_app.
logging.basicConfig(level=logging.WARNING)

import firebase_admin
from firebase_admin import credentials
from flask import Flask, abort, jsonify, render_template as _render_template, request, session

from config import Config
from security import init_security
from utils.logging_setup import init_app as init_logging, log_unexpected
from utils.tracing_setup import init_app as init_tracing


def create_app() -> Flask:
    """Create and configure the Flask application."""
    app = Flask(__name__)

    app.config.from_object(Config)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = Config.ENV == "production"
    # Session-scoped CSRF token (direct-to-GCS upload batches may span > 1 h).
    app.config["WTF_CSRF_TIME_LIMIT"] = None
    app.permanent_session_lifetime = timedelta(
        hours=Config.SESSION_LIFETIME_HOURS,
    )

    # Init tracing before logging so OTel middleware creates the active span first.
    init_tracing(app)
    init_logging(app)

    if not firebase_admin._apps:
        firebase_admin.initialize_app(
            credentials.ApplicationDefault(),
            {"storageBucket": Config.FIREBASE_STORAGE_BUCKET},
        )

    init_security(app)

    from tz import to_mtl
    app.jinja_env.filters["to_mtl"] = to_mtl

    from utils.validators import format_phone_display
    app.jinja_env.filters["phone"] = format_phone_display

    from utils.format_fr import format_cents_fr

    def _cents_fr(cents) -> str:
        """Integer cents → fr-CA amount ("85 000,00 $"); "" when unset."""
        return format_cents_fr(cents) if cents is not None else ""

    app.jinja_env.filters["cents_fr"] = _cents_fr

    from utils.html_attr import jsattr
    app.jinja_env.filters["jsattr"] = jsattr

    from utils.markdown_docx import markdown_to_safe_html

    app.jinja_env.filters["markdown"] = markdown_to_safe_html

    from utils.icons import ms
    app.jinja_env.globals["ms"] = ms

    from routes.auth_routes import auth_bp
    from routes.dashboard import dashboard_bp
    from routes.parties import parties_bp
    from routes.dossiers import dossiers_bp
    from routes.time_expenses import time_expenses_bp
    from routes.invoices import invoices_bp
    from routes.hearings import hearings_bp
    from routes.tasks import tasks_bp
    from routes.protocols import protocols_bp
    from routes.documents import documents_bp
    from routes.notes import notes_bp
    from routes.doc_templates import doc_templates_bp, modeles_bp
    from routes.trust import trust_bp
    from routes.budgets import budgets_bp
    from routes.admin_ledger import admin_bp
    from routes.comptabilite import comptabilite_bp
    from routes.journal_radiations import journal_radiations_bp
    from routes.financial_statements import etats_anciens_bp, etats_bp
    from routes.settings import settings_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(parties_bp)
    app.register_blueprint(dossiers_bp)
    app.register_blueprint(time_expenses_bp)
    app.register_blueprint(invoices_bp)
    app.register_blueprint(hearings_bp)
    app.register_blueprint(tasks_bp)
    app.register_blueprint(protocols_bp)
    app.register_blueprint(documents_bp)
    app.register_blueprint(notes_bp)
    app.register_blueprint(doc_templates_bp)
    app.register_blueprint(modeles_bp)
    app.register_blueprint(trust_bp)
    app.register_blueprint(budgets_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(comptabilite_bp)
    app.register_blueprint(journal_radiations_bp)
    app.register_blueprint(etats_bp)
    app.register_blueprint(etats_anciens_bp)
    app.register_blueprint(settings_bp)

    from routes.calendrier_partage import calendrier_partage_bp
    app.register_blueprint(calendrier_partage_bp)

    from dav import dav_bp
    from dav.carddav import carddav_bp
    from dav.dossier_collections import dossier_dav_bp

    app.register_blueprint(dav_bp)
    app.register_blueprint(carddav_bp)
    app.register_blueprint(dossier_dav_bp)

    # DAV endpoints use HTTP Basic Auth rather than browser cookies.
    from security import csrf
    csrf.exempt(dav_bp)
    csrf.exempt(carddav_bp)
    csrf.exempt(dossier_dav_bp)

    from routes.reception import compteur_reception, reception_bp
    app.register_blueprint(reception_bp)

    # Fail-open nav badge so a missing « portail » database never breaks page renders.
    @app.context_processor
    def inject_reception_badge() -> dict:
        if not session.get("user_id"):
            return {"reception_count": None}
        if request.headers.get("HX-Request") == "true" and not request.headers.get("HX-Boosted"):
            return {"reception_count": None}
        try:
            return {"reception_count": compteur_reception()}
        except Exception:
            return {"reception_count": None}

    from routes.taches_portail import taches_portail_bp
    app.register_blueprint(taches_portail_bp)
    # Machine blueprints: guarded by X-AppEngine-* origin checks, kept separate from browser blueprints.
    csrf.exempt(taches_portail_bp)

    from routes.taches_bookings import taches_bookings_bp
    app.register_blueprint(taches_bookings_bp)
    csrf.exempt(taches_bookings_bp)

    from routes.taches_disponibilites import taches_disponibilites_bp
    app.register_blueprint(taches_disponibilites_bp)
    csrf.exempt(taches_disponibilites_bp)

    from routes.taches_transcriptions import taches_transcriptions_bp
    app.register_blueprint(taches_transcriptions_bp)
    csrf.exempt(taches_transcriptions_bp)

    from routes.taches_outlook import taches_outlook_bp
    app.register_blueprint(taches_outlook_bp)
    csrf.exempt(taches_outlook_bp)

    from routes.taches_factures import taches_factures_bp
    app.register_blueprint(taches_factures_bp)
    csrf.exempt(taches_factures_bp)

    from routes.taches_onedrive import taches_onedrive_bp
    app.register_blueprint(taches_onedrive_bp)
    csrf.exempt(taches_onedrive_bp)

    from routes.taches_supernote import taches_supernote_bp
    app.register_blueprint(taches_supernote_bp)
    csrf.exempt(taches_supernote_bp)

    from mcp import mcp_bp, register_mcp
    register_mcp(app)
    # /mcp uses Bearer auth; /oauth/authorize keeps CSRF via mcp/oauth.py per-view exemptions.
    csrf.exempt(mcp_bp)

    @app.context_processor
    def inject_firebase_config() -> dict[str, str]:
        return {
            "firebase_project_id": app.config["FIREBASE_PROJECT_ID"],
            "firebase_api_key": app.config.get("FIREBASE_API_KEY", ""),
            "firebase_app_id": app.config.get("FIREBASE_APP_ID", ""),
        }

    # Rule 10: cookie-only theme context (never touches Firestore or raises).
    from routes._helpers import theme_context
    app.context_processor(theme_context)

    @app.before_request
    def block_appspot() -> None:
        # Allow App Engine internal dispatches (warmup, cron, Cloud Tasks).
        if request.path.startswith("/_ah/"):
            return None
        from security import is_appengine_internal_request
        if is_appengine_internal_request():
            return None
        host = request.host.split(":", 1)[0].lower().rstrip(".")
        if host == "appspot.com" or host.endswith(".appspot.com"):
            from utils.logging_setup import (
                log_security_event,
                sanitize_log_value,
            )
            log_security_event(
                "appspot_blocked",
                "warning",
                service="default",
                endpoint=sanitize_log_value(request.endpoint or ""),
            )
            abort(403)

    @app.route("/_ah/warmup")
    def warmup() -> tuple[str, int]:
        def _prime(step) -> None:
            try:
                step()
            except Exception:  # pragma: no cover — warmup must never fail loudly
                pass

        def _firestore() -> None:
            from models import db
            db.collection("dav_sync").document("parties").get()

        def _portail() -> None:
            # Non-existent doc opens the portail channel without reading invitations.
            from models import portail_invitation
            portail_invitation._col().document("_warmup").get()

        def _firebase_modules() -> None:
            from firebase_admin import app_check, auth  # noqa: F401

        def _templates() -> None:
            for name in ("base.html", "dashboard/index.html"):
                app.jinja_env.get_template(name)

        for step in (_firestore, _portail, _firebase_modules, _templates):
            _prime(step)
        return "", 200

    @app.route("/offline")
    def offline():
        return _render_template("offline.html")

    @app.route("/.well-known/assetlinks.json")
    def asset_links():
        import json
        data = [{
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": "ca.poirierlavoie.athena",
                "sha256_cert_fingerprints": ["47:3B:05:FB:50:D9:23:0E:51:FC:12:C7:AB:6A:DB:AD:02:FA:85:CB:3A:C9:BE:8E:80:1F:06:5E:7A:8B:D7:11"]
            }
        }]
        return json.dumps(data), 200, {"Content-Type": "application/json"}

    from security import csrf as _csrf, limiter as _limiter

    @app.route("/csp-report", methods=["POST"])
    @_csrf.exempt
    @_limiter.limit("30 per minute")
    def csp_report():  # type: ignore[no-untyped-def]
        """Collect browser CSP violation reports."""
        try:
            payload = request.get_json(force=True, silent=True) or {}
            report = payload.get("csp-report", payload) or {}
            from utils.logging_setup import log_security_event
            log_security_event(
                "csp_violation",
                "warning",
                directive=str(report.get("effective-directive")
                              or report.get("violated-directive") or "")[:120],
                blocked=str(report.get("blocked-uri") or "")[:200],
            )
        except Exception:  # pragma: no cover — reporting must never error
            pass
        return "", 204

    @app.errorhandler(404)
    def page_not_found(e):  # type: ignore[no-untyped-def]
        return _render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def internal_server_error(e):  # type: ignore[no-untyped-def]
        return _render_template("errors/500.html"), 500

    @app.errorhandler(413)
    def request_entity_too_large(e):  # type: ignore[no-untyped-def]
        return _render_template("errors/404.html"), 413

    from flask_wtf.csrf import CSRFError
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):  # type: ignore[no-untyped-def]
        from utils.logging_setup import log_security_event
        log_security_event("csrf_failure", "warning", path=request.path)
        if request.path == "/auth/verify-token":
            return jsonify({
                "ok": False,
                "csrf_expired": True,
                "error": "La page de connexion a expiré. Actualisation…",
            }), 400
        return _render_template("errors/404.html"), 400

    @app.errorhandler(Exception)
    def handle_unexpected(e):  # type: ignore[no-untyped-def]
        # Let HTTPException (4xx/redirects) preserve its status without ERROR logging.
        if isinstance(e, HTTPException):
            return e
        log_unexpected("unhandled exception")
        return _render_template("errors/500.html"), 500

    return app


app = create_app()
