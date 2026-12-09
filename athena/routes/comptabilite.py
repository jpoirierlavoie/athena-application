"""Unified accounting hub — « Comptabilité ».

Presentation-only composer over ``models/trust.get_firm_trust_snapshot``
(shared with the MCP contract) and ``models/admin_ledger.get_firm_admin_snapshot``:
- Read-only: all mutations happen on each register's own routes.
- Fail-closed per section with no creation CTA so outages never read as empty.
- Registers stay separate (never summed) and add no extra Firestore queries.
"""

from flask import Blueprint, render_template

from auth import login_required
from models import admin_ledger as al
from models import financial_statements as fs
from models import trust
from services import types_ecritures as types_service
from utils.logging_setup import log_unexpected

comptabilite_bp = Blueprint("comptabilite", __name__, url_prefix="/comptabilite")


@comptabilite_bp.route("/")
@login_required
def hub() -> str:
    """Render both register summaries; fail-closed per section with no PII in logs."""
    trust_snapshot: dict = {}
    trust_error = False
    try:
        trust_snapshot = trust.get_firm_trust_snapshot()
    except Exception:
        log_unexpected("comptabilite hub: trust snapshot read failed")
        trust_error = True

    admin_snapshot: dict = {}
    admin_error = False
    try:
        admin_snapshot = al.get_firm_admin_snapshot()
    except Exception:
        log_unexpected("comptabilite hub: admin snapshot read failed")
        admin_error = True

    return render_template(
        "comptabilite/index.html",
        trust_accounts=trust_snapshot.get("accounts", []),
        trust_error=trust_error,
        admin_accounts=admin_snapshot.get("accounts", []),
        admin_error=admin_error,
        trust_type_labels=trust.ACCOUNT_TYPE_LABELS,
        admin_type_labels=al.ACCOUNT_TYPE_LABELS,
    )


@comptabilite_bp.route("/types-ecritures")
@login_required
def types_ecritures() -> str:
    """Render the entry-type reference derived from ``services/types_ecritures``."""
    return render_template(
        "comptabilite/types_ecritures.html",
        administration=types_service.administration(),
        fideicommis=types_service.fideicommis(),
        trust_statement=fs.TRUST_STATEMENT_SENTENCE,
    )
