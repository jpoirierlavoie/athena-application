"""Épingles de gabarits et rendu réel du module fidéicommis : hx-include, édition figée du type et échanges OOB."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

_ATHENA = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ATHENA)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import routes.trust as rt
    import routes.admin_ledger as ra

from flask import Flask  # noqa: E402


def _template(name: str) -> str:
    path = os.path.join(_ATHENA, "templates", name)
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_le_select_de_compte_du_journal_porte_hx_include():
    """Le sélecteur de compte conserve les filtres actifs via ``hx-include``."""
    src = _template("trust/list.html")
    for line in src.splitlines():
        if 'name="account_id"' in line and "hx-get" in line:
            assert "hx-include" in line
            break
    else:
        raise AssertionError("account select not found")


def test_le_type_de_compte_est_fige_en_edition():
    """``update_account`` exclut ``account_type`` : le formulaire désactive le champ en édition."""
    src = _template("trust/account_form.html")
    assert "{% if account and account.id %}" in src
    assert "disabled" in src
    # Structural check: disabled edit input precedes create select without forbidding selected on 400 re-render.
    assert src.index("disabled") < src.index('<select name="account_type"')
    creation = src[src.index('<select name="account_type"'):]
    assert "selected" in creation


def test_comptes_et_conciliations_sont_atteignables_sur_mobile():
    for name in ("trust/list.html", "administration/list.html"):
        src = _template(name)
        assert "hidden md:inline-flex" not in src, name
        assert "flex flex-wrap items-center justify-between" in src, name


def test_rows_partial_reemits_export_et_header_oob():
    """Le partial ``rows`` ré-émet export et en-tête OOB hors des branches lignes/vide sous ``HX-Request``."""
    import re

    rows = _template("trust/_transaction_rows.html")
    # Verify hx-swap-oob sits on the same element as the target id.
    assert re.search(r'<div id="trust-export"[^>]*hx-swap-oob="true"', rows)
    assert re.search(r'<div id="trust-header"[^>]*hx-swap-oob="true"', rows)
    assert "request.headers.get('HX-Request')" in rows

    page = _template("trust/list.html")
    assert 'id="trust-export"' in page
    assert 'id="trust-header"' in page
    assert 'hx-target="#trust-rows"' in page


_ACC = {
    "id": "ta1", "name": "Compte général", "account_type": "général",
    "status": "actif", "institution": "BNC", "account_number_last4": "9876",
    "book_balance": 250000, "bank_balance": 200000, "created_at": None,
    "notes": "", "transit": "12345",
}


@pytest.fixture()
def web_rendu(monkeypatch):
    """Rendu réel du journal trust. trust_bp ET admin_bp : trust/form.html
    porte le select admin_account_id, et un url_for('admin_ledger.…') dans
    l'arbre de rendu exige le blueprint enregistré."""
    from utils.format_fr import format_cents_fr
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.jinja_env.globals["ms"] = _ms
    app.jinja_env.globals["csrf_token"] = lambda: "jeton-test"
    app.jinja_env.filters["cents_fr"] = format_cents_fr
    app.register_blueprint(rt.trust_bp)
    app.register_blueprint(ra.admin_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def _journal_lectures(monkeypatch):
    monkeypatch.setattr(rt.trust, "list_accounts", lambda status=None: [dict(_ACC)])
    monkeypatch.setattr(rt.trust, "list_outstanding", lambda aid, as_of=None: [])
    monkeypatch.setattr(rt.trust, "list_in_transit", lambda aid, as_of=None: [])
    monkeypatch.setattr(rt.trust, "list_reconciliations", lambda aid=None: [])
    monkeypatch.setattr(rt.trust, "list_transactions_page",
                        lambda aid, cursor=None, limit=15, offset=0: ([], None))
    monkeypatch.setattr(rt.trust, "count_journal_page", lambda aid: None)


def test_rendu_pleine_page_un_seul_header(web_rendu, monkeypatch):
    _journal_lectures(monkeypatch)
    html = web_rendu.get("/fideicommis/").get_data(as_text=True)
    assert html.count('id="trust-header"') == 1
    assert html.count('id="trust-export"') == 1
    assert "Solde aux livres" in html


def test_echange_htmx_reemet_header_et_export(web_rendu, monkeypatch):
    _journal_lectures(monkeypatch)
    html = web_rendu.get("/fideicommis/",
                         headers={"HX-Request": "true"}).get_data(as_text=True)
    assert html.count('id="trust-header"') == 1
    assert 'hx-swap-oob="true"' in html
    assert html.count('id="trust-export"') == 1
    assert "Solde aux livres" in html


def test_la_fiche_affiche_l_avertissement_d_un_paiement(web_rendu, monkeypatch):
    """Un code d'avertissement inconnu reste ignoré sans recopier l'URL dans la page."""
    entry = {
        "id": "t1", "account_id": "ta1", "sequence": 7, "status": "en_circulation",
        "date": datetime(2026, 9, 10, tzinfo=timezone.utc), "direction": "déboursé",
        "amount": 60000, "method": "chèque", "purpose": "virement_honoraires",
        "counterparty": "Me Avocat", "client_name": "Marie Roy",
        "dossier_id": None, "client_id": None,
        "balance_after_account": 140000, "balance_after_client": 140000,
        "reference": "1042", "description": "", "invoice_external_ref": "P-1",
    }
    monkeypatch.setattr(rt.trust, "get_transaction", lambda tx_id: dict(entry) if tx_id == "t1" else None)
    monkeypatch.setattr(rt.trust, "get_account", lambda aid: dict(_ACC))
    html = web_rendu.get(
        "/fideicommis/t1?avertissement=sans_recette_liee,administration,"
        "facture_autre_client"
    ).get_data(as_text=True)
    assert rt.comptabilite.WARNING_MESSAGES["sans_recette_liee"] in html.replace("&#39;", "'")
    assert "autre client du dossier" not in html
    assert "bg-amber-50 border border-amber-200" in html
    assert "administration," not in html and "avertissement=" not in html
