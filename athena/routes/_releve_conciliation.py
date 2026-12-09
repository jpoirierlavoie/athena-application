"""Reconciliation bank statement web handlers for both registers.

Shared by ``routes/trust.py`` and ``routes/admin_ledger.py`` (CSRF-protected;
JSON endpoints carry ``X-CSRFToken``). Rules stay in ``models/releve_conciliation``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from flask import Response, jsonify, redirect, request, url_for

from config import Config
from models import concurrency
from models import releve_conciliation as rc
from routes._helpers import redirect_after_post
from tz import to_mtl
from utils import storage_identity
from utils.format_fr import format_date_fr
from utils.logging_setup import log_unexpected, sanitize_log_value

BLUEPRINTS = {rc.TRUST: "trust", rc.ADMIN: "admin_ledger"}
_JSON_STATUS = {
    rc.CODE_FORME: 400,
    rc.CODE_REFUS: 422,
    rc.CODE_INDISPONIBLE: 503,
    rc.CODE_INCERTAIN: 503,
}
_RETRY_SECONDS = 2
_FALLBACK = "Opération refusée."

# Closed query-string notice/error maps so tampered parameters never echo to UI.
NOTICES = {
    "retire": "Le relevé a été retiré.",
    "aucun": rc.NOTHING_TO_REMOVE,
}
ERRORS = {
    "introuvable": rc.NOT_FOUND,
    "fige": rc.FROZEN,
    "indisponible": concurrency.READ_UNAVAILABLE_ERROR,
    "retrait": rc.REMOVE_FAILED,
    "incertain": rc.REMOVE_UNCERTAIN,
    "chemin": rc.PATH_REFUSED,
    "fichier": rc.OBJECT_MISSING,
    "consultation": rc.CONSULT_FAILED,
}
_REMOVAL_ERRORS = {
    rc.NOT_FOUND: "introuvable",
    rc.FROZEN: "fige",
}
_TYPE_LABELS = {mime: ext.lstrip(".").upper()
                for ext, mime in reversed(list(rc.MIME_TYPES.items()))}


def _endpoint(register: str, name: str) -> str:
    return f"{BLUEPRINTS[register]}.{name}"


def _worksheet(register: str, rec_id: str, **query) -> str:
    return url_for(_endpoint(register, "reconciliation_worksheet"),
                   rec_id=rec_id, _anchor="releve", **query)


def _size_label(size: object) -> str:
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return ""
    if size < 1024:
        return f"{size} o"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} Ko".replace(".", ",")
    return f"{size / (1024 * 1024):.1f} Mo".replace(".", ",")


def _attached_day(value: object) -> str:
    """Format attachment timestamp in Montréal date (Architecture Rule 5)."""
    if not isinstance(value, datetime):
        return ""
    return format_date_fr(to_mtl(value).date())


def worksheet_view(register: str, rec: dict) -> dict:
    rec_id = rec.get("id") or ""
    joint = rc.has_statement(rec)
    return {
        "joint": joint,
        "fige": joint and rec.get("status") == rc.STATUS_COMPLETED,
        "peut_joindre": rc.accepts_statement(rec),
        "peut_retirer": rc.removable(rec),
        "manquant": rc.statement_missing(rec),
        "brouillon": rec.get("status") == rc.STATUS_DRAFT,
        "type_label": _TYPE_LABELS.get(rec.get("statement_file_type"), ""),
        "taille": _size_label(rec.get("statement_file_size")),
        "joint_le": _attached_day(rec.get("statement_attached_at")),
        "consulter": url_for(_endpoint(register, "reconciliation_statement_consult"),
                             rec_id=rec_id),
        "retirer": url_for(_endpoint(register, "reconciliation_statement_remove"),
                           rec_id=rec_id),
        "accept": rc.ACCEPT,
        "consignes": rc.UPLOAD_HINT,
        "requis": rc.REQUIRED_TO_COMPLETE,
        "message": NOTICES.get(request.args.get("releve", ""), ""),
        "erreur": ERRORS.get(request.args.get("releve_erreur", ""), ""),
        "config": {
            "televersement": url_for(
                _endpoint(register, "reconciliation_statement_session"),
                rec_id=rec_id),
            "finaliser": url_for(
                _endpoint(register, "reconciliation_statement_finalize"),
                rec_id=rec_id),
            "suivant": _worksheet(register, rec_id),
            "incertain": rc.FILING_UNCERTAIN,
            # Completed reconciliations freeze whatever statement gets attached.
            "figer": rc.statement_missing(rec),
        },
    }


def _payload() -> dict:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _json_refusal(outcome: rc.Outcome) -> Response:
    body = {"erreur": " ".join(outcome.errors) or _FALLBACK}
    if outcome.code == rc.CODE_INCERTAIN:
        # Both objects kept so one retry can idempotently settle once the store answers.
        body["incertain"] = True
    resp = jsonify(body)
    resp.status_code = _JSON_STATUS.get(outcome.code, 500)
    if outcome.code == rc.CODE_INCERTAIN:
        resp.headers["Retry-After"] = str(_RETRY_SECONDS)
    return resp


def _request_uid() -> tuple[Optional[str], Optional[Response]]:
    try:
        return storage_identity.request_uid(), None
    except storage_identity.StorageIdentityUnavailable as exc:
        return None, (jsonify({"erreur": storage_identity.public_message(exc)}), 503)


def session(register: str, rec_id: str) -> Response:
    """Open direct GCS resumable upload URL (never logged)."""
    payload = _payload()
    user_id, refused = _request_uid()
    if refused is not None:
        return refused
    # Force https in production where TLS terminates upstream so CORS origin matches.
    scheme = "https" if Config.ENV == "production" else (request.scheme or "http")
    name = payload.get("name")
    outcome = rc.open_statement_upload(
        register, rec_id, name if isinstance(name, str) else "",
        payload.get("size"), user_id, origin=f"{scheme}://{request.host}",
    )
    if outcome.code == rc.CODE_OK:
        return jsonify({"url": outcome.doc["url"], "objet": outcome.doc["objet"]})
    return _json_refusal(outcome)


def finalize(register: str, rec_id: str) -> Response:
    """Attach the staged statement object to the reconciliation."""
    payload = _payload()
    user_id, refused = _request_uid()
    if refused is not None:
        return refused
    objet = payload.get("objet")
    outcome = rc.file_staged_statement(
        register, rec_id, objet if isinstance(objet, str) else "", user_id)
    if outcome.code not in (rc.CODE_JOINT, rc.CODE_REJOUE):
        return _json_refusal(outcome)
    return jsonify({"ok": True, "suivant": _worksheet(register, rec_id)})


def remove(register: str, rec_id: str) -> Response:
    """Remove a draft reconciliation's statement (Architecture Rule 8)."""
    outcome = rc.remove_statement(register, rec_id)
    if outcome.code == rc.CODE_RETIRE:
        return redirect_after_post(_worksheet(register, rec_id, releve="retire"))
    if outcome.errors == [rc.NOTHING_TO_REMOVE]:
        return redirect_after_post(_worksheet(register, rec_id, releve="aucun"))
    if outcome.code == rc.CODE_INCERTAIN:
        code = "incertain"
    elif outcome.code == rc.CODE_INDISPONIBLE:
        code = "retrait"
    else:
        code = next((_REMOVAL_ERRORS[e] for e in outcome.errors
                     if e in _REMOVAL_ERRORS), "retrait")
    return redirect_after_post(_worksheet(register, rec_id, releve_erreur=code))


def consult(register: str, rec_id: str) -> Response:
    """Redirect 302 to a short-lived signed Storage URL."""
    ids = {"register": register, "reconciliation_id": sanitize_log_value(rec_id)}
    try:
        rec = rc.get_reconciliation_strict(register, rec_id)
    except Exception as exc:
        log_unexpected("reconciliation statement: read failed", exc_info=False,
                       error_type=type(exc).__name__, **ids)
        return redirect(_worksheet(register, rec_id, releve_erreur="indisponible"))
    if rec is None:
        return redirect(url_for(_endpoint(register, "reconciliations_list")))
    if not rc.has_statement(rec):
        return redirect(_worksheet(register, rec_id, releve="aucun"))
    try:
        url = rc.consult_url(register, rec)
    except rc.StoredPathRefused:
        log_unexpected("reconciliation statement: stored path refused",
                       exc_info=False, **ids)
        return redirect(_worksheet(register, rec_id, releve_erreur="chemin"))
    except rc.ObjectMissing:
        log_unexpected("reconciliation statement: object missing",
                       exc_info=False, **ids)
        return redirect(_worksheet(register, rec_id, releve_erreur="fichier"))
    except Exception as exc:
        # Log class name only so object names cannot reach logs.
        log_unexpected("reconciliation statement: signing failed",
                       exc_info=False, error_type=type(exc).__name__, **ids)
        return redirect(_worksheet(register, rec_id, releve_erreur="consultation"))
    return redirect(url)


def missing_count(recs: list) -> int:
    return sum(1 for r in recs if rc.statement_missing(r))


VALID_RELEVE_FILTERS = ("", "manquant")


def list_filter() -> str:
    value = request.args.get("releve", "")
    return value if value in VALID_RELEVE_FILTERS else ""
