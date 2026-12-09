"""Integration tests for admin_ledger and trust web routes: pickers, receipt guards, composite fee payments, and HTMX/OOB templates."""

import json
import os
import pathlib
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
    import models.invoice as invoice_model
    import routes.admin_ledger as ra
    import routes.trust as rt

from flask import Flask  # noqa: E402

from tests._accounting_history import FEE_PAYEE  # noqa: E402


@pytest.fixture()
def web():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(ra.admin_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def _post(web, path, payload):
    return web.post(path, data=json.dumps(payload),
                    content_type="application/json")



def test_factures_impayees_offers_only_issued_with_a_live_balance(monkeypatch):
    """Picker filters by live balance (``balance_of > 0``) rather than frozen ``amount_due``."""
    invs = {
        "envoyée": [
            {"id": "a", "invoice_number": "2026-F030", "dossier_file_number": "2026-001",
             "amount_due": 100000, "amount_paid": 100000},
            {"id": "b", "invoice_number": "2026-F031", "dossier_file_number": "2026-002",
             "amount_due": 100000, "amount_paid": 40000},
        ],
        "en_retard": [
            {"id": "c", "invoice_number": "2026-F029", "dossier_file_number": "2026-003",
             "amount_due": 50000, "amount_paid": 0},
        ],
    }
    monkeypatch.setattr(
        invoice_model, "list_invoices",
        lambda status_filter=None, **kw: invs.get(status_filter, []),
    )
    rows = ra._factures_impayees()
    assert [r["id"] for r in rows] == ["c", "b"]
    assert rows[1]["solde_cents"] == 60000


def test_factures_impayees_fails_open_to_empty(monkeypatch):
    def _boom(**kw):
        raise RuntimeError("firestore down")
    monkeypatch.setattr(invoice_model, "list_invoices", _boom)
    assert ra._factures_impayees() == []



def _trap_payment_writers(monkeypatch):
    """Any payment write outside the model's own transaction fails the test."""
    def _trap(*_a, **_k):
        pytest.fail("la route a écrit un paiement hors de la transaction du modèle")
    monkeypatch.setattr(invoice_model, "record_payment", _trap)
    monkeypatch.setattr(invoice_model, "payment_updates", _trap)


def test_la_route_d_administration_n_importe_plus_la_projection():
    assert not hasattr(ra, "projeter_paiement")
    assert not hasattr(ra, "reduire_paiement")


def test_la_creation_d_un_encaissement_ne_projette_rien(web, monkeypatch):
    _trap_payment_writers(monkeypatch)
    monkeypatch.setattr(
        ra.al, "create_transaction",
        lambda data, **kw: ({"id": "t1", "invoice_id": "fac1", "amount": 60000,
                             "date": datetime(2026, 7, 10, tzinfo=timezone.utc)}, []),
    )
    resp = web.post("/administration/", data={
        "account_id": "ops1", "kind": "encaissement_facture", "amount": "600,00",
        "method": "virement", "counterparty": "Jean Tremblay",
        "invoice_id": "fac1", "date": "2026-07-10",
    })
    assert resp.status_code == 302
    assert resp.location.endswith("/administration/t1")


def test_la_contre_passation_d_un_encaissement_ne_reduit_rien(web, monkeypatch):
    _trap_payment_writers(monkeypatch)
    monkeypatch.setattr(ra.al, "get_transaction",
                        lambda t: {"id": t, "invoice_id": "fac1", "amount": 60000})
    monkeypatch.setattr(ra.al, "reverse_transaction",
                        lambda tx_id, reason, reversal_date=None, **kw: ({"id": "rev1"}, []))
    resp = web.post("/administration/t1/contrepasser", data={"reason": "NSF"})
    assert resp.status_code == 302
    assert resp.location.endswith("/administration/rev1")


def test_la_route_d_administration_ecrit_par_le_service_commun():
    import ast

    source = pathlib.Path(_ATHENA, "routes", "admin_ledger.py").read_text(encoding="utf-8")
    writers = {"create_transaction", "update_transaction", "reverse_transaction",
               "clear_transaction", "clear_transactions_bulk", "create_card_payment"}
    reached = {
        node.attr for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr in writers
        and isinstance(node.value, ast.Name) and node.value.id == "al"
    }
    assert reached == set(), reached



@pytest.mark.parametrize("nom", ["releve.docx", "archive.zip", "sans_extension"])
def test_televersement_extension_refusee(web, nom):
    reponse = _post(web, "/administration/api/televersement",
                    {"name": nom, "size": 100})
    assert reponse.status_code == 422


def test_televersement_taille_refusee(web):
    assert _post(web, "/administration/api/televersement",
                 {"name": "recu.pdf", "size": 11 * 1024 * 1024}).status_code == 422
    assert _post(web, "/administration/api/televersement",
                 {"name": "recu.pdf", "size": 0}).status_code == 422


def test_televersement_ouvre_une_session_staging(web, monkeypatch):
    blob = mock.Mock()
    blob.create_resumable_upload_session.return_value = "https://up.example/s1"
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)

    reponse = _post(web, "/administration/api/televersement",
                    {"name": "recu.pdf", "size": 12345})
    assert reponse.status_code == 200
    donnees = reponse.get_json()
    assert donnees["objet"].startswith("staging/u1/")
    kwargs = blob.create_resumable_upload_session.call_args.kwargs
    assert kwargs["size"] == 12345
    assert kwargs["content_type"] == "application/pdf"
    assert kwargs["origin"]

_STAGING_RECU = "staging/u1/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/recu.pdf"


@pytest.mark.parametrize("objet", [
    # Connector upload tickets use a separate staging prefix; finalizing here would bypass ticket validation.
    "staging/u1/mcp/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/upload.pdf",
    "staging/u1/exports/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/dossier.pdf",
    "staging/u1/identite/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/upload.pdf",
    "staging/u1/aaaa/recu.pdf",
    "staging/u1/3F2B8C1E-9D4A-4E6B-8F7A-1C2D3E4F5A6B/recu.pdf",
    "staging/u1/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/",
])
def test_recu_refuse_toute_autre_forme_de_staging_sans_toucher_l_objet(
        web, monkeypatch, objet):
    """Non-receipt staging paths must fail before touching Storage so upload-ticket objects are never consumed."""
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: {"id": t})
    bucket = mock.Mock()
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)

    reponse = _post(web, "/administration/t1/api/recu", {
        "objet": objet, "name": "recu.pdf",
    })
    assert reponse.status_code == 400
    bucket.blob.assert_not_called()


def test_recu_objet_etranger_400(web):
    assert _post(web, "/administration/t1/api/recu", {
        "objet": "staging/autre-uid/x/recu.pdf", "name": "recu.pdf",
    }).status_code == 400
    assert _post(web, "/administration/t1/api/recu", {
        "objet": "users/u1/administration/t1/recu.pdf", "name": "recu.pdf",
    }).status_code == 400


def test_recu_sniff_mismatch_consomme_le_staging(web, monkeypatch):
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: {"id": t})
    blob = mock.MagicMock()
    blob.size = 1000
    blob.download_as_bytes.return_value = b"PK\x03\x04" + b"\x00" * 100
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)

    reponse = _post(web, "/administration/t1/api/recu", {
        "objet": _STAGING_RECU, "name": "recu.pdf",
    })
    assert reponse.status_code == 422
    assert "extension" in reponse.get_json()["erreur"]
    blob.delete.assert_called_once()


def test_recu_heureux_reecrit_attache_et_purge(web, monkeypatch):
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: {"id": t})
    attached = {}

    def _attach(tx_id, path, name, ct, size, *, md5=""):
        attached.update(dict(tx_id=tx_id, path=path, name=name, ct=ct, size=size,
                             md5=md5))
        return {"_previous_receipt_path": None}, []
    monkeypatch.setattr(ra.al, "attach_receipt", _attach)
    monkeypatch.setattr(
        ra.pieces_justificatives, "verser_recu_au_dossier",
        lambda *a, **k: pytest.fail("aucune copie pour une écriture inadmissible"),
    )

    staging = mock.MagicMock()
    staging.size = 1000
    staging.md5_hash = "XUFAKrxLKna5cZ2REBfFkg=="
    staging.download_as_bytes.return_value = b"%PDF-1.7 " + b"\x00" * 100
    dest = mock.MagicMock()
    dest.rewrite.return_value = (None, 1000, 1000)
    bucket = mock.Mock()
    bucket.blob.side_effect = lambda p: staging if p.startswith("staging/") else dest
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)

    reponse = _post(web, "/administration/t9/api/recu", {
        "objet": _STAGING_RECU, "name": "recu.pdf",
    })
    assert reponse.status_code == 200
    assert attached["path"] == (
        "users/u1/administration/t9/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/recu.pdf")
    assert attached["ct"] == "application/pdf"
    assert attached["md5"] == "XUFAKrxLKna5cZ2REBfFkg=="
    assert reponse.get_json() == {"ok": True, "suivant": "/administration/t9"}
    assert dest.content_disposition == "attachment"
    staging.delete.assert_called_once()

_EML_HEAD = (b"From: Fournisseur <factures@fournisseur.example>\r\n"
             b"Subject: Facture F-1\r\n\r\nMerci.")
_OLE2_HEAD = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100


@pytest.mark.parametrize("nom, type_mime", [
    ("facture.eml", "message/rfc822"),
    ("Facture Bell.MSG", "application/vnd.ms-outlook"),
])
def test_televersement_ouvre_une_session_pour_un_courriel(
        web, monkeypatch, nom, type_mime):
    blob = mock.Mock()
    blob.create_resumable_upload_session.return_value = "https://up.example/s1"
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)

    reponse = _post(web, "/administration/api/televersement",
                    {"name": nom, "size": 2048})
    assert reponse.status_code == 200
    kwargs = blob.create_resumable_upload_session.call_args.kwargs
    assert kwargs["content_type"] == type_mime


def test_televersement_refuse_en_nommant_les_formats_du_modele(web):
    reponse = _post(web, "/administration/api/televersement",
                    {"name": "releve.docx", "size": 100})
    assert reponse.status_code == 422
    assert reponse.get_json() == {"erreur": ra.al.RECEIPT_TYPE_REFUSED_FR}
    assert ra.al.RECEIPT_TYPE_REFUSED_FR == (
        "Type de fichier non autorisé. Formats acceptés : "
        "PDF, JPG, PNG, TIFF, EML ou MSG.")
    trop = _post(web, "/administration/api/televersement",
                 {"name": "facture.msg", "size": 11 * 1024 * 1024})
    assert trop.get_json() == {"erreur": ra.al.RECEIPT_SIZE_REFUSED_FR}


def _finaliser(web, monkeypatch, nom, tete):
    """Finalize staged receipt *nom* with header *tete* and return outcome objects."""
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: {"id": t})
    attached = {}

    def _attach(tx_id, path, name, ct, size, *, md5=""):
        attached.update(dict(path=path, name=name, ct=ct))
        return {"_previous_receipt_path": None}, []
    monkeypatch.setattr(ra.al, "attach_receipt", _attach)
    staging = mock.MagicMock()
    staging.size = 1000
    staging.md5_hash = "XUFAKrxLKna5cZ2REBfFkg=="
    staging.download_as_bytes.return_value = tete
    dest = mock.MagicMock()
    dest.rewrite.return_value = (None, 1000, 1000)
    bucket = mock.Mock()
    bucket.blob.side_effect = lambda p: staging if p.startswith("staging/") else dest
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)
    objet = f"staging/u1/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/{nom}"
    reponse = _post(web, "/administration/t9/api/recu",
                    {"objet": objet, "name": nom})
    return reponse, attached, staging, dest


@pytest.mark.parametrize("nom, tete, type_mime", [
    ("facture.eml", _EML_HEAD, "message/rfc822"),
    ("facture.msg", _OLE2_HEAD, "application/vnd.ms-outlook"),
])
def test_recu_accepte_un_courriel_reconnu_a_son_contenu(
        web, monkeypatch, nom, tete, type_mime):
    reponse, attached, staging, dest = _finaliser(web, monkeypatch, nom, tete)
    assert reponse.status_code == 200, reponse.get_json()
    assert attached["ct"] == type_mime
    assert dest.content_type == type_mime
    assert dest.content_disposition == "attachment"
    staging.delete.assert_called_once()


@pytest.mark.parametrize("nom, tete", [
    ("facture.eml", b"%PDF-1.7 " + b"\x00" * 100),
    ("facture.eml", _OLE2_HEAD),
    ("facture.msg", _EML_HEAD),
    ("facture.msg", b"\x89PNG\r\n\x1a\n" + b"\x00" * 100),
])
def test_recu_refuse_un_courriel_que_son_contenu_dement(
        web, monkeypatch, nom, tete):
    reponse, attached, staging, _dest = _finaliser(web, monkeypatch, nom, tete)
    assert reponse.status_code == 422
    assert "extension" in reponse.get_json()["erreur"]
    assert attached == {}
    staging.delete.assert_called_once()


@pytest.mark.parametrize("panne, ligne", [
    ("relecture", "admin: staging blob reload failed: ServiceUnavailable"),
    ("copie", "admin: receipt rewrite failed: ServiceUnavailable"),
])
def test_recu_ne_journalise_que_la_classe_jamais_le_nom_du_fichier(
        web, monkeypatch, caplog, panne, ligne):
    """Log exception class without traceback so Storage object paths (carrying file names) stay out of logs."""
    import logging

    from google.api_core import exceptions as gexc

    objet = ("staging/u1/3f2b8c1e-9d4a-4e6b-8f7a-1c2d3e4f5a6b/"
             "Facture_Tremblay.pdf")
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: {"id": t})
    monkeypatch.setattr(ra.al, "attach_receipt",
                        lambda *a, **k: pytest.fail("reçu attaché"))
    staging = mock.MagicMock()
    staging.size = 1000
    staging.download_as_bytes.return_value = b"%PDF-1.7 " + b"\x00" * 100
    dest = mock.MagicMock()
    if panne == "relecture":
        staging.reload.side_effect = gexc.ServiceUnavailable(f"503 GET {objet}")
    else:
        dest.rewrite.side_effect = gexc.ServiceUnavailable(
            f"503 POST {objet} → users/u1/administration/t1/"
            "Facture_Tremblay.pdf")
    bucket = mock.Mock()
    bucket.blob.side_effect = lambda p: staging if p.startswith("staging/") else dest
    monkeypatch.setattr(ra.storage, "bucket", lambda: bucket)
    caplog.set_level(logging.DEBUG)

    reponse = _post(web, "/administration/t1/api/recu",
                    {"objet": objet, "name": "Facture Tremblay.pdf"})

    assert reponse.status_code == 422
    lignes = [(r.getMessage(), r.exc_info) for r in caplog.records
              if r.name == ra.logger.name]
    assert lignes == [(ligne, None)]
    for r in caplog.records:
        textes = (r.getMessage(), repr(r.exc_info or ""), r.exc_text or "",
                  repr(getattr(r, "json_fields", "")))
        assert not any("Tremblay" in t for t in textes), r



def test_la_route_du_fideicommis_n_atteint_aucun_ecrivain_d_administration():
    """Trust routes must delegate writes to ``services/comptabilite`` rather than importing admin ledger writers."""
    import ast

    source = pathlib.Path(_ATHENA, "routes", "trust.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    writers = {"create_transaction", "reverse_transaction", "clear_transaction",
               "clear_transactions_bulk", "list_by_trust_transaction"}
    reached = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in writers:
            owner = node.value
            if isinstance(owner, ast.Name) and owner.id in ("trust", "admin_ledger", "al"):
                reached.add(f"{owner.id}.{node.attr}")
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("admin_ledger"):
            reached.add(f"import {node.module}")
        # Catch function-local ``from models import admin_ledger`` imports as well.
        if isinstance(node, ast.ImportFrom) and any(
                a.name == "admin_ledger" for a in node.names):
            reached.add(f"from {node.module} import admin_ledger")
        if isinstance(node, ast.Import) and any(
                a.name.endswith("admin_ledger") for a in node.names):
            reached.add("import admin_ledger")
    assert reached == set(), reached
    assert not hasattr(rt, "_creer_recette_administration")
    assert not hasattr(rt, "_contrepasser_recette_administration")
    assert not hasattr(rt, "_resolve_invoice_number")



def _template(name: str) -> str:
    return pathlib.Path(_ATHENA, "templates", name).read_text(encoding="utf-8")


def test_rows_partial_reemits_the_export_links_oob():
    """Export links sit outside ``#admin-rows`` and require ``hx-swap-oob`` re-emission guarded on ``HX-Request``."""
    src = _template("administration/_transaction_rows.html")
    assert 'hx-swap-oob="true"' in src
    assert 'id="admin-export"' in src
    # Header cards sit outside #admin-rows and also need OOB updates on account switch.
    assert 'id="admin-header"' in src
    assert "request.headers.get('HX-Request')" in src
    src_list = _template("administration/list.html")
    assert 'id="admin-export"' in src_list
    assert 'id="admin-header"' in src_list
    assert 'hx-target="#admin-rows"' in src_list
    # Account select needs hx-include so switching accounts preserves active filters.
    for line in src_list.split("\n"):
        if 'name="account_id"' in line:
            assert "hx-include" in line
            break
    else:
        raise AssertionError("account select not found")


def test_no_arrow_functions_in_template_attributes():
    """Avoid ``=>`` in HTML attributes so attribute parsing does not break on HTML tags."""
    for name in os.listdir(os.path.join(_ATHENA, "templates", "administration")):
        src = _template(f"administration/{name}")
        assert "=>" not in src, name


def test_comptabilite_nav_entry_in_both_duplicated_lists():
    src = _template("base.html")
    assert src.count('href="/comptabilite"') == 2
    assert 'href="/administration"' not in src
    assert 'href="/fideicommis"' not in src


def test_form_has_csrf_and_the_ventilation_target():
    src = _template("administration/form.html")
    assert "csrf_token" in src
    assert 'id="ventilation-inputs"' in src
    assert "hx-include=\"#montant-input\"" in src
    # name="q" is load-bearing for hx-include="this" on the dossier picker
    assert 'name="q"' in src


def test_trust_form_offers_the_admin_account_select():
    src = _template("trust/form.html")
    assert 'name="admin_account_id"' in src
    assert "Aucune (saisie manuelle)" not in src


def test_trust_form_tells_an_outage_from_an_absence():
    """Outage state omits the create-account link so users do not open duplicate accounts during a read failure."""
    src = _template("trust/form.html")
    assert "{% elif admin_lisible %}" in src
    assert "indisponibles" in src
    creation = src.index("admin_ledger.account_new")
    panne = src.index("indisponibles")
    assert creation < panne, "le lien « ouvrir un compte » a glissé dans la panne"


_OPS = {
    "id": "ops1", "name": "Opérations", "account_type": "opérations",
    "status": "actif", "ledger_balance": -11498, "institution": "BNC",
    "account_number_last4": "1234", "transit": "12345", "created_at": None,
    "notes": "",
}


def _entry(**over):
    e = {
        "id": "t1", "account_id": "ops1", "sequence": 3,
        "date": datetime(2026, 7, 10, tzinfo=timezone.utc),
        "direction": "déboursé", "kind": "dépense", "amount": 11498,
        "net_amount": 10000, "gst_amount": 500, "qst_amount": 998,
        "category": "loyer", "counterparty": "Immeubles X", "description": "",
        "reference": "", "supplier_invoice_ref": "F-1", "method": "virement",
        "dossier_id": None, "dossier_file_number": "", "dossier_title": "",
        "invoice_id": None, "invoice_number": "", "trust_transaction_id": None,
        "receipt_storage_path": None, "receipt_filename": "",
        "receipt_file_type": "", "receipt_file_size": 0,
        "status": "en_circulation", "cleared_date": None,
        "reconciliation_id": None, "reverses_id": None, "reversed_by_id": None,
        "related_transaction_id": None, "revisions": [],
    }
    e.update(over)
    return e


@pytest.fixture()
def web_rendu(monkeypatch):
    """App rendering full templates (`base.html` static routes included)."""
    from utils.format_fr import format_cents_fr
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.jinja_env.globals["ms"] = _ms
    app.jinja_env.globals["csrf_token"] = lambda: "jeton-test"
    app.jinja_env.filters["cents_fr"] = format_cents_fr

    from utils.html_attr import jsattr
    app.jinja_env.filters["jsattr"] = jsattr
    app.register_blueprint(ra.admin_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def test_rendu_journal_etat_vide(web_rendu, monkeypatch):
    monkeypatch.setattr(ra.al, "list_accounts", lambda status=None: [])
    html = web_rendu.get("/administration/").get_data(as_text=True)
    assert "Aucun compte d'administration" in html
    assert "Créer un premier compte" in html


def test_rendu_journal_avec_solde_courant(web_rendu, monkeypatch):
    monkeypatch.setattr(ra.al, "list_accounts", lambda status=None: [dict(_OPS)])
    monkeypatch.setattr(ra.al, "list_register",
                        lambda aid, df=None, dt=None, limit=10000: ([_entry()], False))
    monkeypatch.setattr(ra.al, "opening_ledger_balance", lambda aid, d: (0, False))
    monkeypatch.setattr(ra.al, "list_outstanding", lambda aid, as_of=None: [])
    monkeypatch.setattr(ra.al, "list_in_transit", lambda aid, as_of=None: [])
    monkeypatch.setattr(ra.al, "list_reconciliations", lambda aid=None: [])
    html = web_rendu.get("/administration/").get_data(as_text=True)
    assert "Immeubles X" in html
    assert "Solde" in html
    assert 'id="admin-export"' in html
    assert html.count('id="admin-export"') == 1


def test_rendu_formulaire_nouvelle(web_rendu, monkeypatch):
    monkeypatch.setattr(ra.al, "list_accounts", lambda status=None: [dict(_OPS)])
    monkeypatch.setattr(ra, "_factures_impayees", lambda: [
        {"id": "f1", "invoice_number": "2026-F031", "dossier": "2026-001",
         "solde_cents": 60000, "solde_fmt": "600,00 $"},
    ])
    html = web_rendu.get("/administration/nouvelle").get_data(as_text=True)
    assert 'name="kind"' in html
    assert "2026-F031" in html
    assert 'id="ventilation-inputs"' in html
    assert "Déjà compensée" in html


def test_rendu_detail_minimal(web_rendu, monkeypatch):
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: _entry())
    monkeypatch.setattr(ra.al, "get_account", lambda a: dict(_OPS))
    monkeypatch.setattr(ra.al, "get_lock_floor", lambda a: None)
    html = web_rendu.get("/administration/t1").get_data(as_text=True)
    assert "Écriture n" in html
    assert "Pièce justificative" in html
    assert "Contre-passer" in html
    assert "Modifier" in html


def test_rendu_edit_survit_a_une_apostrophe_dans_le_titre(web_rendu, monkeypatch):
    """Render ``x-data`` values via ``|jsattr`` (entity-encoded JSON) rather than raw single-quoted JS strings."""
    entry = _entry(dossier_id="d1", dossier_file_number="2026-004",
                   dossier_title="Succession de L'Heureux")
    monkeypatch.setattr(ra.al, "get_transaction", lambda t: entry)
    monkeypatch.setattr(ra.al, "get_lock_floor", lambda a: None)
    monkeypatch.setattr(ra.al, "list_accounts", lambda status=None: [dict(_OPS)])
    monkeypatch.setattr(
        ra, "get_dossier",
        lambda d: {"id": d, "file_number": "2026-004",
                   "title": "Succession de L'Heureux"},
    )
    html = web_rendu.get("/administration/t1/modifier").get_data(as_text=True)
    assert ("dossierDisplay: &#34;2026-004 — Succession de L&#39;Heureux&#34;"
            in html)
    assert "dossierDisplay: '" not in html



@pytest.fixture()
def web_trust():
    """Blueprint fidéicommis seul avec rendu bouchonné pour isoler les gardes de route."""
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(rt.trust_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def _form_virement(**over) -> dict:
    payload = {
        "account_id": "acc1", "direction": "déboursé", "amount": "600,00",
        "purpose": "virement_honoraires", "method": "virement",
        "counterparty": FEE_PAYEE, "dossier_id": "dos1", "client_id": "cli1",
        "date": "2026-07-10", "admin_account_id": "ops1",
    }
    payload.update(over)
    return payload


def _bouchonner_rendu(monkeypatch):
    monkeypatch.setattr(
        rt, "render_template",
        lambda _tpl, **ctx: " | ".join(ctx.get("errors") or []),
    )
    monkeypatch.setattr(rt.trust, "list_accounts", lambda **kw: [])
    monkeypatch.setattr(rt, "get_dossier", lambda _d: None)
    monkeypatch.setattr(rt, "_factures_emises", lambda _d=None: [])
    monkeypatch.setattr(rt.comptabilite, "comptes_operations_actifs",
                        lambda: ([{"id": "ops1"}], True))


def test_un_paiement_dhonoraires_sans_compte_est_refuse_avant_toute_ecriture(
    web_trust, monkeypatch
):
    _bouchonner_rendu(monkeypatch)
    from models import fee_payment

    monkeypatch.setattr(fee_payment.trust, "_prepare_create",
                        lambda *a, **k: pytest.fail("rien ne doit se préparer"))
    resp = web_trust.post("/fideicommis/", data=_form_virement(admin_account_id=""))

    assert resp.status_code == 400
    assert "compte d'administration" in resp.get_data(as_text=True)


def test_la_garde_ne_vise_que_le_paiement_dhonoraires(web_trust, monkeypatch):
    _bouchonner_rendu(monkeypatch)
    appels = []

    def _ct(data, **kw):
        appels.append(data)
        return {"id": "t1", **data}, []
    monkeypatch.setattr(rt.trust, "create_transaction", _ct)
    monkeypatch.setattr(rt.comptabilite.fee_payment, "create_fee_payment",
                        lambda *a, **k: pytest.fail("aucun paiement d'honoraires attendu"))

    resp = web_trust.post("/fideicommis/", data=_form_virement(
        purpose="dépôt_client", direction="recette", admin_account_id=""))

    assert resp.status_code == 302
    assert len(appels) == 1


def test_le_paiement_d_honoraires_passe_par_l_operation_unique(
    web_trust, monkeypatch
):
    _bouchonner_rendu(monkeypatch)
    recus = {}

    def _paiement(data, **kw):
        recus.update(data=data, **kw)
        return {"ok": True, "errors": [], "reason": None, "warnings": [],
                "trust_entry": {"id": "t1"}, "admin_recette": {"id": "a1"},
                "invoice": None, "client_balance": None}
    monkeypatch.setattr(rt.comptabilite, "enregistrer_paiement_honoraires", _paiement)

    resp = web_trust.post("/fideicommis/", data=_form_virement(admin_date="2026-07-12"))

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/fideicommis/t1")
    assert "avertissement" not in resp.headers["Location"]
    assert recus["admin_account_id"] == "ops1"
    assert recus["admin_date"] == datetime(2026, 7, 12, tzinfo=timezone.utc)
    assert recus["allow_external_ref"] is True
    assert "admin_date" not in recus["data"] and "admin_date_raw" not in recus["data"]


def test_un_refus_de_la_recette_refuse_tout_le_paiement(web_trust, monkeypatch):
    _bouchonner_rendu(monkeypatch)
    monkeypatch.setattr(
        rt.comptabilite, "enregistrer_paiement_honoraires",
        lambda data, **kw: {"ok": False, "errors": ["Ce compte d'administration est fermé."],
                            "reason": "compte_administration_fermé", "warnings": [],
                            "trust_entry": None, "admin_recette": None,
                            "invoice": None, "client_balance": None},
    )

    resp = web_trust.post("/fideicommis/", data=_form_virement())

    assert resp.status_code == 400
    assert "Ce compte d'administration est fermé." in resp.get_data(as_text=True)


def test_une_date_de_depot_illisible_est_refusee_avant_toute_ecriture(
    web_trust, monkeypatch
):
    _bouchonner_rendu(monkeypatch)
    monkeypatch.setattr(rt.comptabilite, "enregistrer_paiement_honoraires",
                        lambda *a, **k: pytest.fail("rien ne doit s'inscrire"))
    resp = web_trust.post("/fideicommis/", data=_form_virement(admin_date="31/02/2026"))
    assert resp.status_code == 400
    assert "date du dépôt au compte d'administration est invalide" in resp.get_data(as_text=True)


def test_la_facture_d_un_autre_client_est_refusee_au_formulaire(web_trust, monkeypatch):
    _bouchonner_rendu(monkeypatch)
    message = rt.trust._ABORT_MESSAGES["facture_autre_client"]
    monkeypatch.setattr(
        rt.comptabilite, "enregistrer_paiement_honoraires",
        lambda data, **kw: {"ok": False, "errors": [message],
                            "reason": "facture_autre_client", "warnings": [],
                            "warning_codes": [], "trust_entry": None,
                            "admin_recette": None, "invoice": None,
                            "client_balance": None},
    )
    resp = web_trust.post("/fideicommis/", data=_form_virement())
    assert resp.status_code == 400
    assert message in resp.get_data(as_text=True)
    assert "Location" not in resp.headers


def test_un_avertissement_de_contre_passation_voyage_jusqu_a_la_fiche(web_trust, monkeypatch):
    passed: dict = {}

    def _reverse(tx_id, reason, *, expected_etag=None):
        passed["expected_etag"] = expected_etag
        return {"ok": True, "errors": [], "reason": None,
                "warnings": ["…"],
                "warning_codes": ["sans_recette_liee", "solde_compense_negatif"],
                "reversal": {"id": "r1"}}

    monkeypatch.setattr(rt.comptabilite, "contrepasser_ecriture_fideicommis", _reverse)
    resp = web_trust.post("/fideicommis/t1/contrepasser", data={"reason": "erreur"})
    assert resp.status_code == 302
    assert passed == {"expected_etag": None}
    assert "/fideicommis/r1?" in resp.headers["Location"]
    assert "avertissement=sans_recette_liee,solde_compense_negatif" in resp.headers["Location"]


def test_la_fiche_dit_les_avertissements_connus_et_tait_les_autres(web_trust, monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(rt, "render_template",
                        lambda tpl, **ctx: captured.update(tpl=tpl, **ctx) or "ok")
    monkeypatch.setattr(rt.trust, "get_transaction", lambda tx_id: {"id": tx_id, "account_id": "acc1"})
    monkeypatch.setattr(rt.trust, "get_account", lambda aid: {"id": aid})
    resp = web_trust.get("/fideicommis/t1?avertissement=sans_recette_liee,forge,"
                         "<script>,facture_autre_client,sans_recette_liee")
    assert resp.status_code == 200
    assert captured["tpl"] == "trust/detail.html"
    assert captured["avertissements"] == [
        rt.comptabilite.WARNING_MESSAGES["sans_recette_liee"]]
    captured.clear()
    web_trust.get("/fideicommis/t1")
    assert captured["avertissements"] == []
