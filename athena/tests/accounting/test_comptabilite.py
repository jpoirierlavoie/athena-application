"""Hub Comptabilité en lecture seule : rendu réel multi-blueprints, fail-closed par section et séparation des soldes."""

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
    import routes.comptabilite as rc
    import routes.journal_radiations as rj
    import routes.trust as rt
    import routes.admin_ledger as ra

from flask import Flask  # noqa: E402


_TRUST_SNAP = {
    "accounts": [
        {
            "id": "ta1", "name": "Compte général en fidéicommis",
            "account_type": "général", "status": "actif",
            "institution": "BNC", "account_number_last4": "9876",
            "book_balance": 250000, "bank_balance": 200000,
            "last_reconciliation_date": None, "never_reconciled": False,
            "reconciliation_overdue": False,
        },
    ],
    "total_held_cents": 250000,
    "reconciliation_overdue": False,
}

_ADMIN_SNAP = {
    "accounts": [
        {
            "id": "aa1", "name": "Opérations", "account_type": "opérations",
            "status": "actif", "institution": "BNC",
            "account_number_last4": "1234", "ledger_balance": 130000,
            "display_balance": 130000, "balance_label": "Solde",
            "last_reconciliation_date": None, "never_reconciled": True,
            "reconciliation_overdue": False,
        },
        {
            "id": "aa2", "name": "Carte corporative",
            "account_type": "carte_crédit", "status": "actif",
            "institution": "BNC", "account_number_last4": "5678",
            "ledger_balance": -45000,
            "display_balance": 45000, "balance_label": "Solde dû",
            "last_reconciliation_date": None, "never_reconciled": False,
            "reconciliation_overdue": True,
        },
    ],
    "reconciliation_overdue": True,
}


@pytest.fixture()
def web_rendu(monkeypatch):
    """App de rendu réel enregistrant les blueprints requis par les ``url_for`` du hub."""
    from utils.format_fr import format_cents_fr
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.jinja_env.globals["ms"] = _ms
    app.jinja_env.globals["csrf_token"] = lambda: "jeton-test"
    app.jinja_env.filters["cents_fr"] = format_cents_fr
    app.register_blueprint(rc.comptabilite_bp)
    app.register_blueprint(rj.journal_radiations_bp)
    app.register_blueprint(rt.trust_bp)
    app.register_blueprint(ra.admin_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def _snapshots(monkeypatch, trust_snap=None, admin_snap=None):
    monkeypatch.setattr(
        rc.trust, "get_firm_trust_snapshot",
        (lambda: dict(trust_snap)) if trust_snap is not None else _boom,
    )
    monkeypatch.setattr(
        rc.al, "get_firm_admin_snapshot",
        (lambda: dict(admin_snap)) if admin_snap is not None else _boom,
    )


def _boom():
    raise RuntimeError("firestore indisponible")



def test_rendu_nominal_deux_sections(web_rendu, monkeypatch):
    _snapshots(monkeypatch, _TRUST_SNAP, _ADMIN_SNAP)
    html = web_rendu.get("/comptabilite/").get_data(as_text=True)

    from utils.format_fr import format_cents_fr

    assert "Fidéicommis" in html and "Administration" in html
    assert "Compte général en fidéicommis" in html
    assert "Opérations" in html and "Carte corporative" in html
    assert "Solde aux livres" in html
    assert "Solde dû" in html
    assert format_cents_fr(45000) in html
    assert format_cents_fr(250000) in html


def test_les_actions_menent_aux_ecrans_des_modules(web_rendu, monkeypatch):
    _snapshots(monkeypatch, _TRUST_SNAP, _ADMIN_SNAP)
    html = web_rendu.get("/comptabilite/").get_data(as_text=True)

    assert "/fideicommis/?account_id=ta1" in html
    assert "/fideicommis/comptes/ta1" in html
    assert "/administration/?account_id=aa2" in html
    assert "/administration/comptes/aa1" in html
    assert "/fideicommis/comptes/nouveau" in html
    assert "/administration/comptes/nouveau" in html
    assert "/fideicommis/conciliations/nouvelle?account_id=ta1" in html
    assert "/administration/conciliations/nouvelle?account_id=aa1" in html
    assert html.count("Relevés manquants") == 2
    assert "/fideicommis/conciliations/?releve=manquant" in html
    assert "/administration/conciliations/?releve=manquant" in html


def test_badges_type_ferme_et_conciliation(web_rendu, monkeypatch):
    """Un compte fermé n'offre pas Concilier (sélecteur limité aux actifs) et ne passe jamais en retard."""
    trust_snap = dict(_TRUST_SNAP)
    trust_snap["accounts"] = [dict(_TRUST_SNAP["accounts"][0],
                                   status="fermé",
                                   reconciliation_overdue=False)]
    _snapshots(monkeypatch, trust_snap, _ADMIN_SNAP)
    html = web_rendu.get("/comptabilite/").get_data(as_text=True)

    from markupsafe import escape

    assert "Général" in html
    assert str(escape("Compte d'opérations")) in html
    assert "Carte de crédit" in html
    assert "Fermé" in html
    assert "Conciliation en retard" in html
    assert "Jamais concilié" in html
    assert "/fideicommis/?account_id=ta1" in html
    assert "/fideicommis/conciliations/nouvelle?account_id=ta1" not in html
    assert "/administration/conciliations/nouvelle?account_id=aa2" in html


def test_aucun_total_combine(web_rendu, monkeypatch):
    """Le hub n'additionne jamais fidéicommis, opérations et cartes ; ``format_cents_fr`` emploie des NBSP."""
    from utils.format_fr import format_cents_fr

    _snapshots(monkeypatch, _TRUST_SNAP, _ADMIN_SNAP)
    html = web_rendu.get("/comptabilite/").get_data(as_text=True)

    for cents in (380000, 425000, 335000, 205000, 295000, 85000, 175000):
        assert format_cents_fr(cents) not in html, cents
    assert "Total" not in html and "total" not in html



def test_panne_trust_la_section_admin_rend_encore(web_rendu, monkeypatch):
    _snapshots(monkeypatch, trust_snap=None, admin_snap=_ADMIN_SNAP)
    reponse = web_rendu.get("/comptabilite/")
    html = reponse.get_data(as_text=True)

    assert reponse.status_code == 200
    assert "Les comptes en fidéicommis sont temporairement indisponibles" in html
    assert "Carte corporative" in html
    # Une panne ne doit jamais afficher de bouton de création qui inviterait un compte en double.
    assert "Aucun compte configuré." not in html
    assert "/fideicommis/comptes/nouveau" not in html
    assert "/administration/comptes/nouveau" in html


def test_panne_admin_le_miroir(web_rendu, monkeypatch):
    _snapshots(monkeypatch, trust_snap=_TRUST_SNAP, admin_snap=None)
    reponse = web_rendu.get("/comptabilite/")
    html = reponse.get_data(as_text=True)

    assert reponse.status_code == 200
    assert "Les comptes d'administration sont temporairement indisponibles" in html
    assert "Compte général en fidéicommis" in html
    assert "Aucun compte configuré." not in html
    assert "/administration/comptes/nouveau" not in html
    assert "/fideicommis/comptes/nouveau" in html


def test_etats_vides_avec_lecture_reussie(web_rendu, monkeypatch):
    _snapshots(monkeypatch, {"accounts": []}, {"accounts": []})
    html = web_rendu.get("/comptabilite/").get_data(as_text=True)

    assert html.count("Aucun compte configuré.") == 2
    assert "/fideicommis/comptes/nouveau" in html
    assert "/administration/comptes/nouveau" in html
    assert "indisponibles" not in html



def _source() -> str:
    path = os.path.join(_ATHENA, "templates", "comptabilite", "index.html")
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_le_gabarit_ne_code_aucun_chemin_en_dur():
    src = _source()
    assert "/fideicommis" not in src
    assert "/administration" not in src


def test_le_gabarit_est_statique_et_sans_fleches():
    """Le hub reste un rendu serveur sans script ni fonction fléchée pouvant casser le parsing d'attributs."""
    src = _source()
    assert "=>" not in src
    assert "<script" not in src
    assert "hx-" not in src


_TRUST_ACC = dict(_TRUST_SNAP["accounts"][0])


def test_conciliation_trust_preselectionnee_depuis_le_hub(web_rendu, monkeypatch):
    autre = dict(_TRUST_ACC, id="ta2", name="Compte spécial")
    monkeypatch.setattr(rt.trust, "list_accounts",
                        lambda status=None: [dict(_TRUST_ACC), autre])
    html = web_rendu.get(
        "/fideicommis/conciliations/nouvelle?account_id=ta2"
    ).get_data(as_text=True)
    assert 'value="ta2" selected' in html
    assert 'value="ta1" selected' not in html


def test_conciliation_admin_preselectionnee_depuis_le_hub(web_rendu, monkeypatch):
    monkeypatch.setattr(ra.al, "list_accounts",
                        lambda status=None: [dict(a) for a in _ADMIN_SNAP["accounts"]])
    html = web_rendu.get(
        "/administration/conciliations/nouvelle?account_id=aa2"
    ).get_data(as_text=True)
    assert 'value="aa2" selected' in html
    assert 'value="aa1" selected' not in html


def test_conciliation_sans_parametre_ne_preselectionne_rien(web_rendu, monkeypatch):
    monkeypatch.setattr(rt.trust, "list_accounts",
                        lambda status=None: [dict(_TRUST_ACC)])
    html = web_rendu.get("/fideicommis/conciliations/nouvelle").get_data(as_text=True)
    assert "selected" not in html


def test_les_details_de_compte_precisent_le_compte_a_concilier():
    for name in ("trust/account_detail.html", "administration/account_detail.html"):
        with open(os.path.join(_ATHENA, "templates", name), encoding="utf-8") as f:
            src = f.read()
        assert "reconciliation_new', account_id=account.id" in src, name


def test_les_listes_de_comptes_offrent_la_vue_d_ensemble(web_rendu, monkeypatch):
    monkeypatch.setattr(rt.trust, "list_accounts",
                        lambda status=None: [dict(_TRUST_ACC)])
    html = web_rendu.get("/fideicommis/comptes/").get_data(as_text=True)
    assert "/comptabilite/" in html

    monkeypatch.setattr(ra.al, "get_firm_admin_snapshot",
                        lambda: dict(_ADMIN_SNAP))
    html = web_rendu.get("/administration/comptes/").get_data(as_text=True)
    assert "/comptabilite/" in html


def test_la_route_est_en_lecture_seule():
    app = Flask(__name__)
    app.register_blueprint(rc.comptabilite_bp)
    for rule in app.url_map.iter_rules():
        if rule.endpoint.startswith("comptabilite."):
            assert rule.methods <= {"GET", "HEAD", "OPTIONS"}, rule
