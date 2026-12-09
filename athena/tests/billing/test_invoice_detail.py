"""Invoice detail sheet renders stored data without reproducing a client-facing invoice facsimile."""

import os
import pathlib
import sys
from datetime import datetime, timezone

import pytest
from jinja2 import Environment, FileSystemLoader

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from utils.format_fr import format_cents_fr, format_rate_fr
from utils.icons import ms

TEMPLATE = "invoices/detail.html"
_TEMPLATES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "templates"
)


class _Args:
    def get(self, _key, default=None):
        return default


class _Request:
    args = _Args()


def _invoice(**over) -> dict:
    doc = {
        "id": "inv-1",
        "invoice_number": "2026-001-03",
        "dossier_id": "d-1",
        "dossier_file_number": "2026-001",
        "dossier_title": "Tremblay c. Lavoie",
        "client_id": "p-1",
        "client_name": "M. Jean Tremblay",
        "billing_address": {
            "name": "M. Jean Tremblay", "street": "12 rue des Érables",
            "unit": "", "city": "Montréal", "province": "QC",
            "postal_code": "H2X 1Y4",
        },
        "date": datetime(2026, 8, 1, tzinfo=timezone.utc),
        "due_date": datetime(2026, 8, 31, tzinfo=timezone.utc),
        "status": "envoyée",
        "subtotal_fees": 150000, "subtotal_expenses": 10500,
        "subtotal": 160500,
        "gst_rate": 500, "gst_amount": 8025,
        "qst_rate": 9975, "qst_amount": 16010,
        "total": 184535,
        "retainer_applied": 0, "amount_due": 184535,
        "amount_paid": 0, "paid_date": None,
        "gst_number": "123456789 RT0001", "qst_number": "1234567890 TQ0001",
        "notes": "Merci de votre confiance.",
    }
    doc.update(over)
    return doc


def _render(**over) -> str:
    invoice = _invoice(**over.pop("invoice", {}))
    env = Environment(loader=FileSystemLoader(_TEMPLATES_DIR), autoescape=True)
    env.globals.update(
        url_for=lambda endpoint, **kw: f"/{endpoint}",
        csrf_token=lambda: "tok",
        ms=ms,
        request=_Request(),
    )
    env.filters["cents_fr"] = lambda c: format_cents_fr(c) if c is not None else ""
    ctx = {
        "invoice": invoice,
        "fee_items": [{
            "type": "fee", "date": datetime(2026, 7, 15, tzinfo=timezone.utc),
            "description": "Rédaction de la défense", "hours": 5.0,
            "rate": 30000, "amount": 150000, "taxable": True,
        }],
        "expense_items": [{
            "type": "expense", "date": datetime(2026, 7, 20, tzinfo=timezone.utc),
            "description": "Timbre judiciaire", "amount": 10500,
            "taxable": False,
        }],
        "transitions": ("en_retard", "annulée"),
        "balance": invoice["amount_due"] - invoice["amount_paid"],
        "gst_rate_display": format_rate_fr(invoice["gst_rate"], 100),
        "qst_rate_display": format_rate_fr(invoice["qst_rate"], 1000),
        "status_labels": {"envoyée": "Envoyée", "payée": "Payée"},
        # Sans cette cle, Jinja leve a l'iteration d'un Undefined et
        # TOUS les tests du fichier tombent, pas seulement ceux du bloc.
        "paiements": [],
        "method_labels": {"virement": "Virement", "cheque": "Chèque"},
        "tx_status_labels": {"compensée": "Compensée",
                             "en_circulation": "En circulation",
                             "annulée": "Annulée"},
        "return_to": "",
    }
    ctx.update(over)
    tpl = env.get_template(TEMPLATE)
    return "".join(tpl.blocks["content"](tpl.new_context(ctx)))



def test_renders_the_stored_data():
    html = _render()
    assert "2026-001-03" in html
    assert "M. Jean Tremblay" in html
    assert "2026-08-01" in html and "2026-08-31" in html
    assert "Rédaction de la défense" in html
    assert "Timbre judiciaire" in html
    assert "12 rue des Érables" in html
    assert "123456789 RT0001" in html
    assert "Merci de votre confiance." in html
    assert "Solde" in html
    assert format_cents_fr(184535) in html


def test_a_legacy_invoice_s_payment_terms_are_never_shown():
    """Legacy ``payment_terms`` values remain stored but are never displayed."""
    html = _render(invoice={
        "payment_terms": "Payable sous 45 jours — CONDITIONS-HÉRITÉES-Z7"})
    assert "Merci de votre confiance." in html
    assert "CONDITIONS-HÉRITÉES" not in html
    assert "Conditions" not in html


def test_tax_rates_come_from_the_invoice_not_from_hardcoded_markup():
    html = _render(
        invoice={"gst_rate": 700, "qst_rate": 8500},
        gst_rate_display=format_rate_fr(700, 100),
        qst_rate_display=format_rate_fr(8500, 1000),
    )
    assert f"TPS ({format_rate_fr(700, 100)})" in html
    assert f"TVQ ({format_rate_fr(8500, 1000)})" in html
    assert "9,975" not in html


def test_balance_is_labelled_solde_and_amount_due_never_is():
    html = _render(
        invoice={"retainer_applied": 50000, "amount_due": 134535,
                 "amount_paid": 134535,
                 "paid_date": datetime(2026, 8, 5, tzinfo=timezone.utc)},
        balance=0,
    )
    assert "Montant dû à l'émission" in html
    assert "Encaissé" in html
    assert "Solde" in html
    assert format_cents_fr(0) in html


def test_the_payment_form_is_gone_and_the_sheet_only_reports():
    """Invoice detail reports payments read-only without exposing an inline payment form."""
    html = _render()
    assert "Encaissement" not in html
    assert "invoice_record_payment" not in html
    assert "Paiements" in html


def test_the_empty_state_says_where_a_payment_is_recorded():
    html = _render()
    assert "Aucun paiement inscrit en comptabilité" in html
    assert "Administration" in html


def test_a_draft_is_not_told_to_go_and_record_a_payment():
    html = _render(invoice={"status": "brouillon"})
    assert "Aucun paiement inscrit en comptabilité" in html
    assert "Administration" not in html


def test_the_block_lists_entries_and_keeps_the_reversed_ones():
    html = _render(paiements=[
        {"id": "t1", "date": datetime(2026, 8, 3, tzinfo=timezone.utc),
         "method": "virement", "reference": "VIR-9", "amount": 174347,
         "status": "compensée", "reversed_by_id": ""},
        {"id": "t2", "date": datetime(2026, 8, 9, tzinfo=timezone.utc),
         "method": "cheque", "reference": "CHQ-4", "amount": 50000,
         "status": "annulée", "reversed_by_id": "t3"},
    ])
    assert "VIR-9" in html and "CHQ-4" in html
    assert "Virement" in html and "Chèque" in html
    assert "contre-passée" in html
    assert format_cents_fr(174347) in html


def test_word_button_is_the_client_document_path():
    assert "Note d'honoraires (Word)" in _render()
    assert "Note d'honoraires (Word)" not in _render(
        invoice={"status": "annulée"}
    )



@pytest.mark.parametrize("marker", [
    ">FACTURE<",
    "data-print",
    "no-print",
    "print-container",
])
def test_document_render_markers_are_gone(marker):
    assert marker not in _render()


def test_template_declares_no_print_stylesheet():
    src = pathlib.Path(_TEMPLATES_DIR, "invoices", "detail.html").read_text(encoding="utf-8")
    # Check detail.html contains no print stylesheet or head block.
    assert "{% block head %}" not in src
    assert "@media print {" not in src


def test_route_context_carries_no_firm_block():
    from routes import invoices as invoices_routes

    assert "firm" not in invoices_routes._template_context()
    assert not hasattr(invoices_routes, "_firm_info")


def test_the_payment_endpoint_no_longer_exists():
    from flask import Flask

    from routes import invoices as invoices_routes

    app = Flask(__name__)
    app.register_blueprint(invoices_routes.invoices_bp)
    regles = [str(r) for r in app.url_map.iter_rules()]
    assert not any("paiement" in r for r in regles), regles
    assert not hasattr(invoices_routes, "invoice_record_payment")


def test_the_accounting_module_is_the_only_writer_of_a_payment():
    """AST guard allowing ``record_payment`` only in ``models/invoice`` and idempotent maintenance scripts."""
    racine = pathlib.Path(__file__).resolve().parent.parent.parent
    appelants = set()
    for chemin in list((racine / "routes").glob("*.py")) + \
            list((racine / "models").glob("*.py")) + \
            list((racine / "mcp").glob("*.py")) + \
            list((racine / "services").glob("*.py")) + \
            list((racine / "scripts").glob("*.py")):
        texte = chemin.read_text(encoding="utf-8")
        if "record_payment(" in texte and chemin.name != "invoice.py":
            appelants.add(chemin.name)
    # Keep services/ in scope even after projection helper removal.
    assert appelants == set(), appelants



def test_no_template_offers_to_mark_an_invoice_paid_by_hand():
    src = pathlib.Path(_TEMPLATES_DIR, "invoices", "detail.html").read_text(encoding="utf-8")
    assert "Marquer comme payée" not in src


def test_a_hand_set_paid_invoice_offers_to_reopen_with_a_confirmation():
    """Paid invoices label the target transition as « Rouvrir » rather than « Marquer comme envoyée »."""
    html = _render(
        invoice={"status": "payée", "amount_paid": 0},
        transitions=("envoyée",),
    )
    assert "Rouvrir la facture" in html
    assert "Marquer comme envoyée" not in html
    assert "data-confirm=" in html
    assert "sans encaissement inscrit en comptabilité" in html


def test_a_ledger_backed_paid_invoice_offers_no_reopen():
    """Ledger-backed paid invoices omit reopen UI so ``payée -> envoyée -> annulée`` cannot release billed time."""
    html = _render(
        invoice={"status": "payée", "amount_paid": 184535},
        transitions=(),
    )
    assert "Rouvrir la facture" not in html
    assert "invoice_update_status" not in html



def test_the_action_row_wraps_on_a_phone():
    """Use ``flex-wrap`` and vertical ``gap-y-1`` only so action buttons fit 375 px without forcing wrapping at 1024 px."""
    import re

    html = _render(invoice={"status": "brouillon"}, can_edit_draft=True,
                   transitions=("envoyée", "annulée"))
    debut = html.index("Modifier le brouillon")
    rangee, groupe = re.findall(r'<div class="([^"]*)"', html[:debut])[-2:]
    assert "justify-between" in rangee.split(), rangee
    assert "flex-wrap" in rangee.split(), rangee
    assert "flex-wrap" in groupe.split(), groupe
    ecarts = [c for c in rangee.split() if c.startswith("gap-")]
    assert ecarts and all(c.startswith("gap-y-") for c in ecarts), rangee
    for bouton in ("Note d'honoraires (Word)", "Marquer comme envoyée",
                   "Annuler"):
        assert html.index(bouton) > debut, bouton



def test_journal_rows_skip_the_line_items_read_on_fee_only_invoices(monkeypatch):
    """Fee-only invoices skip the unbounded ``lineitems`` read since ``expense_split`` is trivially ``(0, 0)``."""
    from routes import invoices as invoices_routes

    calls = []

    def _spy(invoice_id):
        calls.append(invoice_id)
        return [
            {"type": "expense", "amount": 4000, "taxable": True},
            {"type": "expense", "amount": 1500, "taxable": False},
        ]

    monkeypatch.setattr(invoices_routes, "list_line_items", _spy)

    fee_only = {
        "id": "f1", "date": datetime(2026, 3, 1, tzinfo=timezone.utc),
        "invoice_number": "2026-F001", "subtotal_fees": 150000,
        "subtotal_expenses": 0, "subtotal": 150000, "gst_amount": 7500,
        "qst_amount": 14963, "total": 172463, "amount_paid": 0,
        "amount_due": 172463, "status": "envoyée",
    }
    with_expenses = dict(
        fee_only, id="f2", invoice_number="2026-F002",
        subtotal_expenses=5500, subtotal=155500,
    )

    rows = invoices_routes._journal_rows([fee_only, with_expenses])

    assert calls == ["f2"]
    assert (rows[0]["debours_tx"], rows[0]["debours_ntx"]) == (0, 0)
    assert (rows[1]["debours_tx"], rows[1]["debours_ntx"]) == (4000, 1500)
    assert rows[1]["debours_tx"] + rows[1]["debours_ntx"] == 5500



def test_a_voided_invoice_shows_the_reason_its_void_recorded():
    html = _render(invoice={"status": "annulée",
                            "void_reason": "Facturée au <mauvais> dossier."},
                   transitions=())
    assert "Motif de l'annulation" in html
    assert "Facturée au &lt;mauvais&gt; dossier." in html


def test_no_reason_block_without_a_reason_or_before_a_void():
    assert "Motif de l'annulation" not in _render(
        invoice={"status": "annulée", "void_reason": ""}, transitions=())
    assert "Motif de l'annulation" not in _render(
        invoice={"void_reason": "Reste d'un brouillon."})


def test_the_back_link_names_the_list_honoraires():
    import re

    def label(html: str, href: str) -> str:
        body = re.search(rf'<a href="{re.escape(href)}"[^>]*>(.*?)</a>', html, re.S)
        return re.sub(r"<[^>]+>", " ", body.group(1)).split()[-1]

    assert label(_render(), "/invoices.invoice_list") == "Honoraires"
    assert label(_render(return_to="/dossiers/d1"), "/dossiers/d1") == "Retour"
