"""États financiers — firm financial statements page and PDF (``/finances/``).

GET-only behind ``@login_required``. Intentionally non-htmx (Architecture
Rule 8 exception): htmx history restores omit App Check tokens in production.
``etats_anciens_bp`` keeps 302 redirects from ``/comptabilite/etats/``.
"""

from __future__ import annotations

from flask import Blueprint, redirect, render_template, request, url_for

from auth import login_required
from models import financial_statements as fs
from services import financial_statements as statements_service
from utils import deadlines, periods
from utils.logging_setup import log_admin_ledger_event

etats_bp = Blueprint("etats_financiers", __name__, url_prefix="/finances")
etats_anciens_bp = Blueprint("etats_financiers_anciens", __name__,
                             url_prefix="/comptabilite/etats")
_TEMPLATE = "finances/etats.html"

_ERRORS = {
    "pdf_indisponible": (
        "Le PDF n'a pas été produit : un état qu'il doit contenir est "
        "indisponible pour cette période — la raison figure dans sa section, "
        "ci-dessous."
    ),
}


def _period_or_refusal(today):
    slug = request.args.get("periode", "")
    if slug == "":
        return periods.default_period(today, fs.BOOKS_START), ""
    return periods.parse_period(slug, today=today, books_start=fs.BOOKS_START)


def _navigation(period, today) -> dict:
    nav = {"slug": period.slug, "previous": None, "next": None}
    if periods.has_previous(period, fs.BOOKS_START):
        nav["previous"] = periods.previous(period).slug
    if periods.has_next(period, today):
        nav["next"] = periods.following(period).slug
    return nav


@etats_bp.route("/")
@login_required
def index():
    today = deadlines.today_mtl()
    options = periods.options(today, fs.BOOKS_START)
    period, refusal = _period_or_refusal(today)
    if period is None:
        return render_template(_TEMPLATE, view=None,
                               refusal=refusal, options=options, nav=None,
                               error=""), 400
    _statements, view, _counts = statements_service.build(
        period, today=today, now=deadlines.now_utc())
    return render_template(
        _TEMPLATE, view=view, refusal="", options=options,
        nav=_navigation(period, today),
        error=_ERRORS.get(request.args.get("erreur", ""), ""))


@etats_bp.route("/pdf")
@login_required
def pdf():
    today = deadlines.today_mtl()
    period, refusal = _period_or_refusal(today)
    if period is None:
        return render_template(_TEMPLATE, view=None,
                               refusal=refusal,
                               options=periods.options(today, fs.BOOKS_START),
                               nav=None, error=""), 400
    statements, view, counts = statements_service.build(
        period, today=today, now=deadlines.now_utc())
    if fs.pdf_refusal(statements):
        return redirect(url_for("etats_financiers.index", periode=period.slug,
                                erreur="pdf_indisponible"))
    # Lazy import: avoids loading reportlab on routes that never export PDFs.
    from utils.cabinet import cabinet_dict
    from utils.financial_statements_pdf import build_financial_statements_pdf

    cabinet = cabinet_dict()
    firm = cabinet.get("organisation") or cabinet.get("nom") or ""
    log_admin_ledger_event("admin_export", format="pdf",
                           document="etats_financiers", period_kind=period.kind,
                           counts=counts)
    return build_financial_statements_pdf(
        sections=view["sections"] + [view["points"]],
        period_label=periods.label_fr(period), span=periods.span_fr(period),
        as_of_line=view["as_of_line"], firm_name=firm,
        generated_at=statements.now,
        filename=f"etats-financiers_{period.slug}.pdf",
        notices=[view["computed_line"], view["floors_heading"], *view["floors"]],
    )


def _moved(endpoint: str):
    slug = request.args.get("periode", "")
    return redirect(url_for(endpoint, periode=slug or None))


@etats_anciens_bp.route("/")
@login_required
def ancien_index():
    return _moved("etats_financiers.index")


@etats_anciens_bp.route("/pdf")
@login_required
def ancien_pdf():
    return _moved("etats_financiers.pdf")
