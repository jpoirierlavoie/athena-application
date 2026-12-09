"""Authentication routes: login, token verification, logout, MFA setup/manage."""

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from auth import (
    clear_inactive_auth_session,
    is_session_active,
    login_required,
    revoke_current_session,
    verify_and_create_session,
)
from security import limiter, safe_internal_redirect

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


@auth_bp.route("/login")
def login() -> str:
    """Render the login page (or redirect if already authenticated)."""
    if is_session_active():
        return redirect(url_for("dashboard.index"))
    clear_inactive_auth_session()

    return render_template("auth/login.html")


@auth_bp.route("/verify-token", methods=["POST"])
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_LOGIN", "5 per minute"))
def verify_token() -> tuple[Response, int]:
    """Verify the Firebase ID token POSTed by the client-side SDK.

    Returns a JSON-like response consumed by the login page JS.
    """
    id_token = request.form.get("id_token", "")
    if not id_token:
        return jsonify({"ok": False, "error": "Jeton manquant."}), 400

    success, error_msg = verify_and_create_session(id_token)
    if success:
        next_url = safe_internal_redirect(
            request.args.get("next"), url_for("dashboard.index")
        )
        return jsonify({"ok": True, "redirect": next_url}), 200

    return jsonify({"ok": False, "error": error_msg or "Accès non autorisé."}), 403


# Keep 302 (never cached 301) redirects to « Paramètres → Sécurité » for old links.


@auth_bp.route("/mfa-setup")
@login_required
def mfa_setup() -> Response:
    """Redirige vers « Paramètres → Sécurité »."""
    return redirect(url_for("settings.securite"))


@auth_bp.route("/mfa-manage")
@login_required
def mfa_manage() -> Response:
    """Redirige vers « Paramètres → Sécurité »."""
    return redirect(url_for("settings.securite"))


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout() -> str:
    """Clear the session and redirect to login."""
    from utils.logging_setup import log_auth_event

    revoke_current_session()
    session.clear()
    log_auth_event("logout", "success")
    return redirect(url_for("auth.login"))
