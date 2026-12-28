"""Periodic App Engine cron handler for two-way Supernote To-Do sync.

MACHINE blueprint — no ``@login_required``, CSRF-exempt in ``main.py``,
reachable only by App Engine cron (``X-Appengine-Cron: true`` stripped from
external traffic).
"""

from __future__ import annotations

from flask import Blueprint, abort, jsonify, request

from config import Config
from services import miroir_supernote
from utils.logging_setup import log_supernote_mirror_event, log_unexpected
from utils.supernote_client import SupernoteApiError

taches_supernote_bp = Blueprint(
    "taches_supernote", __name__, url_prefix="/taches/supernote"
)


@taches_supernote_bp.get("/sync")
def sync():
    """Run one periodic two-way Athena <-> Supernote To-Do sync pass."""
    if request.headers.get("X-Appengine-Cron") != "true":
        abort(403)

    if not Config.MIROIR_SUPERNOTE_ACTIF:
        return jsonify({"actif": False}), 200
    if not Config.miroir_supernote_configured():
        log_supernote_mirror_event(
            "miroir_supernote_sweep", outcome="refused", reason="not_configured"
        )
        return jsonify({"actif": True, "configured": False}), 200

    try:
        stats = miroir_supernote.executer_synchro()
    except SupernoteApiError as exc:
        # Return 200 on transient upstream errors to avoid cron retry storms.
        log_supernote_mirror_event(
            "miroir_supernote_sweep",
            outcome="failure",
            reason=exc.reason,
            status_code=exc.status_code,
        )
        return jsonify({"actif": True, "outcome": "error"}), 200
    except Exception as exc:
        log_supernote_mirror_event(
            "miroir_supernote_sweep",
            outcome="failure",
            reason="unexpected",
            error_type=type(exc).__name__,
        )
        log_unexpected(
            "taches_supernote cron sweep failed",
            exc_info=False,
            error_type=type(exc).__name__,
        )
        return jsonify({"actif": True, "outcome": "error"}), 200

    return jsonify(stats), 200
