"""« Journal des radiations et intérêts » — derived read-only register view.

GET-only behind ``@login_required`` under ``/comptabilite/radiations/``.
Entries and totals come from ``models/financial_statements.write_off_journal``
and ``services/financial_statements.build_write_off_journal``. CSV/PDF
exports refuse when the period read is unavailable.
"""

from __future__ import annotations

import csv
import io

from flask import Blueprint, Response, redirect, render_template, request, url_for

from auth import login_required
from models import financial_statements as fs
from pagination import paginate
from routes._helpers import is_htmx
from routes.invoices import (
    CREDIT_NOTE_CANCELLED,
    CREDIT_NOTE_STANDING,
    WRITE_OFF_KIND_LABELS,
)
from services import financial_statements as statements_service
from utils import deadlines, periods
from utils.format_fr import format_date_fr, format_rate_fr

journal_radiations_bp = Blueprint("journal_radiations", __name__,
                                  url_prefix="/comptabilite/radiations")
_TEMPLATE = "comptabilite/radiations.html"
_ROWS_TEMPLATE = "comptabilite/_radiations_rows.html"
_ROWS_TARGET = "#radiations-rows"
EXPORT_FORMATS = ("csv", "pdf")

_ERRORS = {
    "export_indisponible": (
        "L'exportation n'a pas été produite : le journal est indisponible "
        "pour cette période — la raison figure ci-dessous."
    ),
}


def _period_or_refusal(today):
    slug = request.args.get("periode", "") or periods.month_of(today).slug
    return periods.parse_period(slug, today=today, books_start=fs.BOOKS_START)


def _navigation(period, today) -> dict:
    nav = {"slug": period.slug, "previous": None, "next": None}
    if periods.has_previous(period, fs.BOOKS_START):
        nav["previous"] = periods.previous(period).slug
    if periods.has_next(period, today):
        nav["next"] = periods.following(period).slug
    return nav


def _capitalised(text: str) -> str:
    return text[:1].upper() + text[1:]


def _heading(journal: fs.WriteOffJournal) -> dict:
    if journal.in_progress:
        as_of_line = (f"Période en cours : les écritures jusqu'au "
                      f"{format_date_fr(journal.as_of)} inclusivement.")
    else:
        as_of_line = f"Arrêté au {format_date_fr(journal.as_of)}."
    return {"period_label": _capitalised(periods.label_fr(journal.period)),
            "span": _capitalised(periods.span_fr(journal.period)),
            "as_of_line": as_of_line}


def _rows(journal: fs.WriteOffJournal) -> list[dict]:
    """Build write-off rows (date-only ISO format per Architecture Rule 5)."""
    return [{
        "date": e.day.isoformat(),
        "credit_note_number": e.credit_note_number,
        "invoice_number": e.invoice_number,
        "invoice_id": e.invoice_id,
        "client": e.client_name,
        "kind": WRITE_OFF_KIND_LABELS[e.kind],
        "bad_debt": e.bad_debt,
        "gst": e.gst,
        "qst": e.qst,
        "receivables": e.receivables,
        "state": CREDIT_NOTE_STANDING if e.standing else CREDIT_NOTE_CANCELLED,
        "standing": e.standing,
        "reason": e.reason,
    } for e in journal.entries]


def _interest_rows(journal: fs.WriteOffJournal) -> list[dict]:
    """The journal's overdue-interest rows, oldest first."""
    return [{
        "date": e.day.isoformat(),
        "interest_notice_number": e.interest_notice_number,
        "invoice_number": e.invoice_number,
        "invoice_id": e.invoice_id,
        "client": e.client_name,
        "kind": "Avis d'intérêts" if e.kind == "avis_interets" else "Contre-passation",
        "period": f"{e.period_start.isoformat()} → {e.period_end.isoformat()} ({e.days} j)",
        "principal": e.principal,
        "rate": format_rate_fr(e.rate_bps, 100),
        "receivables": e.receivables,
        "interest_revenue": e.interest_revenue,
        "state": CREDIT_NOTE_STANDING if e.standing else "annulé",
        "standing": e.standing,
        "reason": e.reason,
    } for e in journal.interest_entries]


def _band(columns=fs.JOURNAL_COLUMNS) -> list[tuple[str, int]]:
    runs: list[list] = []
    for _key, _label, side in columns:
        if runs and runs[-1][0] == side:
            runs[-1][1] += 1
        else:
            runs.append([side, 1])
    return [(side, span) for side, span in runs]


def _context(journal: fs.WriteOffJournal, period) -> dict:
    rows = list(reversed(_rows(journal)))
    rows, pagination = paginate(rows, request.args.get("page", 1, type=int))
    pagination.update(url=url_for("journal_radiations.index"),
                      target=_ROWS_TARGET, extra_vals={"periode": period.slug})
    interest_rows = list(reversed(_interest_rows(journal)))
    return {
        "journal": journal,
        "heading": _heading(journal),
        "rows": rows,
        "pagination": pagination,
        "count": len(journal.entries),
        "columns": fs.JOURNAL_COLUMNS,
        "band": _band(fs.JOURNAL_COLUMNS),
        # No total over a journal that could not be read (« indisponible »).
        "totals": [] if journal.unavailable else [
            {"label": label, "side": side, "value": journal.totals[key]}
            for key, label, side in fs.JOURNAL_COLUMNS if side],
        "interest_rows": interest_rows,
        "interest_columns": fs.INTEREST_JOURNAL_COLUMNS,
        "interest_band": _band(fs.INTEREST_JOURNAL_COLUMNS),
        "interest_count": len(journal.interest_entries),
        "interest_total": journal.interest_total,
        "slug": period.slug,
        "entry_sentence": fs.JOURNAL_ENTRY_SENTENCE,
        "totals_sentence": fs.JOURNAL_TOTALS_SENTENCE,
        "interest_sentence": fs.JOURNAL_INTEREST_SENTENCE,
    }


def _refused(refusal: str, today):
    return render_template(_TEMPLATE, journal=None, refusal=refusal,
                           options=periods.options(today, fs.BOOKS_START),
                           nav=None, error=""), 400


@journal_radiations_bp.route("/")
@login_required
def index():
    today = deadlines.today_mtl()
    period, refusal = _period_or_refusal(today)
    if period is None:
        return _refused(refusal, today)
    journal = statements_service.build_write_off_journal(period, today=today)
    ctx = _context(journal, period)
    if is_htmx():
        return render_template(_ROWS_TEMPLATE, **ctx)
    return render_template(
        _TEMPLATE, refusal="", options=periods.options(today, fs.BOOKS_START),
        nav=_navigation(period, today),
        error=_ERRORS.get(request.args.get("erreur", ""), ""), **ctx)


@journal_radiations_bp.route("/export/<fmt>")
@login_required
def export(fmt: str):
    """Export full period as CSV or PDF (refused when journal is unavailable)."""
    if fmt not in EXPORT_FORMATS:
        return "Format non supporté", 400
    today = deadlines.today_mtl()
    period, refusal = _period_or_refusal(today)
    if period is None:
        return _refused(refusal, today)
    journal = statements_service.build_write_off_journal(period, today=today)
    if journal.unavailable:
        return redirect(url_for("journal_radiations.index", periode=period.slug,
                                erreur="export_indisponible"))
    rows = _rows(journal)
    interest_rows = _interest_rows(journal)
    if fmt == "csv":
        from utils.export_csv import export_csv, neutralize_formula

        if not interest_rows:
            return export_csv(
                rows=rows,
                columns=[(key, label) for key, label, _side in fs.JOURNAL_COLUMNS],
                filename=f"journal-radiations_{period.slug}.csv",
                cents_fields=list(fs.JOURNAL_MONEY_KEYS),
            )
        out = io.StringIO()
        out.write("\ufeff")
        writer = csv.writer(out, quoting=csv.QUOTE_MINIMAL)
        rad_cols = [(key, label) for key, label, _side in fs.JOURNAL_COLUMNS]
        rad_cents = set(fs.JOURNAL_MONEY_KEYS)
        writer.writerow([label for _k, label in rad_cols])
        for row in rows:
            writer.writerow([
                f"{int(row[k] or 0) / 100:.2f}" if k in rad_cents
                else neutralize_formula(str(row.get(k) or ""))
                for k, _l in rad_cols
            ])
        writer.writerow([])
        ai_cols = [(key, label) for key, label, _side in fs.INTEREST_JOURNAL_COLUMNS]
        ai_cents = {"principal", *fs.INTEREST_JOURNAL_MONEY_KEYS}
        writer.writerow([label for _k, label in ai_cols])
        for row in interest_rows:
            writer.writerow([
                f"{int(row[k] or 0) / 100:.2f}" if k in ai_cents
                else neutralize_formula(str(row.get(k) or ""))
                for k, _l in ai_cols
            ])
        return Response(
            out.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="journal-radiations_{period.slug}.csv"'
                )
            },
        )
    from utils.journal_radiations_pdf import build_write_off_journal_pdf

    heading = _heading(journal)
    return build_write_off_journal_pdf(
        rows, columns=fs.JOURNAL_COLUMNS,
        subtitle_lines=[
            f"Période : {periods.label_fr(period)}, {periods.span_fr(period)}",
            heading["as_of_line"], fs.JOURNAL_ENTRY_SENTENCE,
            fs.JOURNAL_TOTALS_SENTENCE, fs.JOURNAL_INTEREST_SENTENCE],
        generated_at=deadlines.now_utc(),
        filename=f"journal-radiations_{period.slug}.pdf",
        interest_rows=interest_rows,
        interest_columns=fs.INTEREST_JOURNAL_COLUMNS,
    )
