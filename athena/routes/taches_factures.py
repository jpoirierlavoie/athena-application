"""Daily invoice lateness sweep — marks overdue « envoyée » invoices « en_retard ».

MACHINE blueprint — no @login_required, CSRF-exempt (main.py), reachable
only by App Engine cron (``X-Appengine-Cron: true`` stripped from external
traffic). Writes are stamped « cron » via ``routes/taches_*.py``; gated
behind ``Config.FACTURES_RETARD_ACTIF`` and bounded by ``OVERDUE_SWEEP_CAP``.
"""

from flask import Blueprint, abort, jsonify, request

from config import Config
from utils.logging_setup import log_unexpected

taches_factures_bp = Blueprint(
    "taches_factures", __name__, url_prefix="/taches/factures"
)


@taches_factures_bp.get("/retards")
def retards():
    if request.headers.get("X-Appengine-Cron") != "true":
        abort(403)

    if not Config.FACTURES_RETARD_ACTIF:
        return jsonify({"actif": False})

    # Lazy imports: main.py imports this module at startup.
    from models import concurrency
    from models import invoice as invoice_model
    from utils import deadlines
    from utils.logging_setup import log_invoice_overdue_sweep

    today = deadlines.today_mtl()
    try:
        sent = invoice_model.list_sent_invoices_strict()
    except Exception as exc:
        # Class name only: exception messages may echo stored values.
        log_invoice_overdue_sweep(
            "failure", reason="lecture", error_type=type(exc).__name__)
        return jsonify({"actif": True, "erreur": "lecture"}), 200

    late, unjudged = invoice_model.overdue_among(sent, today=today)
    cap = invoice_model.OVERDUE_SWEEP_CAP
    counts = {
        "seen": len(sent),
        "overdue": len(late),
        "marked": 0,
        "refused": 0,
        "errors": len(unjudged),
        "remaining": max(0, len(late) - cap),
    }
    for invoice in late[:cap]:
        try:
            _written, errors = invoice_model.update_status_report(
                invoice["id"], "en_retard",
                expected_etag=concurrency.etag_of(invoice),
                cause="echeance",
            )
        except Exception:
            log_unexpected("invoice overdue sweep: mark raised",
                           invoice_id=str(invoice.get("id") or ""))
            counts["errors"] += 1
            continue
        if not errors:
            counts["marked"] += 1
        elif errors == [invoice_model.STATUS_UPDATE_FAILED]:
            counts["errors"] += 1
        else:
            counts["refused"] += 1

    log_invoice_overdue_sweep(**counts)
    return jsonify({"actif": True, **counts})
