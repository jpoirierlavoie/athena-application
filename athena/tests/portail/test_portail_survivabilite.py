"""Survivabilité du lien d'invitation Firebase à usage unique : dégradation sans destruction et ré-entrée."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")
os.environ.setdefault("PORTAIL_SECRET_KEY", "test-portail-secret")

import client.app as client_app  # noqa: E402
from client import limiter  # noqa: E402
from client.config import INVITATION_MAX_RENVOIS  # noqa: E402
from client.i18n import tr  # noqa: E402
from client.services import invitations, stockage, taches  # noqa: E402


@pytest.fixture(scope="module")
def app():
    with mock.patch("utils.tracing_setup.init_app"):
        with mock.patch.object(client_app, "_init_firebase"):
            application = client_app.create_portail_app()
    application.config["TESTING"] = True
    limiter.enabled = False
    yield application
    limiter.enabled = True


@pytest.fixture()
def web(app):
    return app.test_client()


def _invitation(**over) -> dict:
    now = datetime.now(timezone.utc)
    base = {
        "id": "inv1", "type": "documents", "email": "client@exemple.com",
        "statut": "ouverte", "display_label": "Dossier 2026-001",
        "dossier_id": "d1", "created_at": now,
        "expires_at": now + timedelta(days=10),
        "quota_files": 3, "quota_mb": 10,
        "soumissions": [], "accuses": {}, "resend_count": 0,
    }
    base.update(over)
    return base


@pytest.fixture()
def connecte(web, monkeypatch):
    monkeypatch.setattr(invitations, "lire", lambda inv_id: _invitation())
    with web.session_transaction() as s:
        s["inv_id"] = "inv1"
        s["uid"] = "u1"
        s["email"] = "client@exemple.com"
    return _invitation()


def _post_json(web, path, payload):
    with mock.patch("flask_wtf.csrf.validate_csrf", return_value=None):
        return web.post(path, data=json.dumps(payload),
                        content_type="application/json")


def _lire_qui_leve(*_a, **_k):
    raise invitations.LectureIndisponible


def _upload(web, **over):
    charge = {"name": "a.pdf", "size": 10,
              "content_type": "application/pdf"}
    charge.update(over)
    return _post_json(web, "/api/televersement", charge)


# ── Panne de lecture ≠ révocation ────────────────────────────────────────


def test_lecture_indisponible_donne_503_et_preserve_la_session(
        web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire", _lire_qui_leve)
    r = _post_json(web, "/api/finaliser", {"files": []})
    assert r.status_code == 503
    with web.session_transaction() as s:
        assert s.get("inv_id") == "inv1"


def test_lecture_indisponible_sur_session_donne_503(web, monkeypatch):
    """Le code du lien est déjà consommé ici : une panne de lecture doit rendre 503."""
    monkeypatch.setattr(invitations, "lire", _lire_qui_leve)
    with mock.patch("firebase_admin.auth.verify_id_token", return_value={
        "portail": True, "email_verified": True,
        "email": "client@exemple.com", "uid": "u1",
        "auth_time": datetime.now(timezone.utc).timestamp(),
    }):
        r = _post_json(web, "/session", {"token": "t", "i": "inv1"})
    assert r.status_code == 503


def test_renvoi_reste_identique_pendant_une_panne(web, monkeypatch):
    monkeypatch.setattr(invitations, "chercher_par_email", lambda e: [])
    monkeypatch.setattr(invitations, "lire", lambda i: None)
    attendu = _post_json(web, "/api/renvoi", {"courriel": "x@exemple.com"})
    monkeypatch.setattr(invitations, "lire", _lire_qui_leve)
    monkeypatch.setattr(invitations, "chercher_par_email", _lire_qui_leve)
    pendant = _post_json(web, "/api/renvoi",
                         {"courriel": "x@exemple.com", "i": "inv1"})
    assert pendant.status_code == attendu.status_code == 200
    assert pendant.get_json() == attendu.get_json()


def test_refus_ne_vide_pas_le_secret_csrf(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="révoquée"))
    with web.session_transaction() as s:
        s["csrf_token"] = "secret-csrf"
    _post_json(web, "/api/finaliser", {"files": []})
    with web.session_transaction() as s:
        assert "inv_id" not in s
        assert s.get("csrf_token") == "secret-csrf"


# ── Renvoi : repli et plafond ────────────────────────────────────────────


def test_renvoi_retombe_sur_une_invitation_active_si_i_est_perime(
        web, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(id="vieille", statut="traitée"))
    monkeypatch.setattr(
        invitations, "chercher_par_email",
        lambda e: [_invitation(id="neuve", statut="ouverte")],
    )
    signale = mock.Mock()
    monkeypatch.setattr(taches, "signaler", signale)
    r = _post_json(web, "/api/renvoi",
                   {"courriel": "client@exemple.com", "i": "vieille"})
    assert r.status_code == 200
    signale.assert_called_once_with("renvoi", "neuve")


def test_renvoi_refuse_au_dela_du_plafond_mais_repond_pareil(web, monkeypatch):
    monkeypatch.setattr(
        invitations, "lire",
        lambda i: _invitation(resend_count=INVITATION_MAX_RENVOIS),
    )
    monkeypatch.setattr(invitations, "chercher_par_email", lambda e: [])
    signale = mock.Mock()
    monkeypatch.setattr(taches, "signaler", signale)
    r = _post_json(web, "/api/renvoi",
                   {"courriel": "client@exemple.com", "i": "inv1"})
    assert r.status_code == 200
    assert r.get_json() == {"message": tr("renvoi_constant_reply", "fr")}
    signale.assert_not_called()


def test_message_de_renvoi_porte_le_canal_de_secours():
    """Le plafond étant silencieux, le message doit proposer le canal de secours."""
    assert "737-2525" in tr("renvoi_constant_reply", "fr")
    assert "737-2525" in tr("renvoi_constant_reply", "en")


# ── Ré-entrée après « soumise » ──────────────────────────────────────────


def test_soumise_autorise_encore_le_televersement(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="soumise"))
    monkeypatch.setattr(stockage, "ouvrir_session_reprenable",
                        lambda *a, **k: "https://upload.example/x")
    assert _upload(web).status_code == 200


def test_traitee_est_terminal(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="traitée"))
    assert _upload(web).status_code == 401


def test_traitee_refuse_aussi_la_finalisation(web, connecte, monkeypatch):
    """Une invitation traitée refuse la finalisation (fichiers purgés, enveloppe archivée)."""
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="traitée"))
    assert _post_json(web, "/api/finaliser", {"files": []}).status_code == 401


def test_soumise_expiree_reste_refusee(web, connecte, monkeypatch):
    """Un simple test d'appartenance laisserait téléverser une invitation expirée."""
    monkeypatch.setattr(invitations, "lire", lambda i: _invitation(
        statut="soumise",
        expires_at=datetime.now(timezone.utc) - timedelta(days=1),
    ))
    assert _upload(web).status_code == 401

def test_finaliser_survit_a_un_statut_soumise(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="soumise"))
    monkeypatch.setattr(stockage, "ecrire_enveloppe", mock.Mock())
    monkeypatch.setattr(taches, "signaler", mock.Mock())
    with web.session_transaction() as s:
        s["batch"] = "B1"
    r = _post_json(web, "/api/finaliser", {"files": [
        {"objet": "submissions/inv1/B1/files/001_a.pdf", "name": "a.pdf",
         "size": 10, "content_type": "application/pdf"},
    ]})
    assert r.status_code == 200


def test_finaliser_refuse_encore_une_invitation_revoquee(
        web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="révoquée"))
    monkeypatch.setattr(stockage, "ecrire_enveloppe", mock.Mock())
    with web.session_transaction() as s:
        s["batch"] = "B1"
    r = _post_json(web, "/api/finaliser", {"files": [
        {"objet": "submissions/inv1/B1/files/001_a.pdf", "name": "a.pdf",
         "size": 10, "content_type": "application/pdf"},
    ]})
    assert r.status_code == 401

def test_quota_cumule_sur_les_lots_precedents(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire", lambda i: _invitation(
        statut="soumise",
        soumissions=[{"batch": "B0", "files_count": 3, "total_bytes": 10}],
    ))
    r = _upload(web)
    assert r.status_code == 422
    assert "Nombre maximal" in r.get_json()["erreur"]

def test_compteur_de_session_ne_double_compte_pas(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire", lambda i: _invitation(
        statut="soumise",
        soumissions=[{"batch": "B0", "files_count": 1, "total_bytes": 5}],
    ))
    monkeypatch.setattr(stockage, "ouvrir_session_reprenable",
                        lambda *a, **k: "https://upload.example/x")
    assert _upload(web).status_code == 200
    with web.session_transaction() as s:
        assert s["files_count"] == 1
        assert s["total_bytes"] == 10


# ── /entree réutilise une session vivante ────────────────────────────────


def test_entree_redirige_une_session_vivante_vers_documents(web, connecte):
    r = web.get("/entree?i=inv1")
    assert r.status_code == 302
    assert "/documents" in r.headers["Location"]

def test_entree_ne_deconnecte_pas_sur_un_i_etranger(web, connecte):
    web.get("/entree?i=autre")
    with web.session_transaction() as s:
        assert s.get("inv_id") == "inv1"

def test_entree_ne_livre_pas_la_session_d_autrui_sur_un_i_etranger(
    web, connecte
):
    """Un « ?i= » étranger sur navigateur partagé ne doit pas ouvrir la session d'un autre client."""
    r = web.get("/entree?i=autre")
    assert r.status_code == 200
    with web.session_transaction() as s:
        assert s.get("inv_id") == "inv1"

def test_entree_sans_i_reutilise_encore_la_session(web, connecte):
    r = web.get("/entree")
    assert r.status_code == 302
    assert "/documents" in r.headers["Location"]

def test_entree_expiree_ne_ment_pas_et_ne_piege_pas(web, connecte, monkeypatch):
    """Une invitation expirée reste au statut « envoyée » et mène à la demande d'un nouveau lien, jamais à /confirmation."""
    passe = datetime.now(timezone.utc) - timedelta(days=1)
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(expires_at=passe))
    r = web.get("/entree?i=inv1")
    assert r.status_code == 200


def test_entree_soumise_puis_expiree_mene_a_la_confirmation(
    web, connecte, monkeypatch
):
    """Une invitation soumise reste sur /documents tant qu'elle est ouverte, puis mène à /confirmation une fois expirée."""
    passe = datetime.now(timezone.utc) - timedelta(days=1)
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="soumise",
                                              expires_at=passe))
    r = web.get("/entree?i=inv1")
    assert r.status_code == 302
    assert "/confirmation" in r.headers["Location"]


def test_entree_soumise_encore_ouverte_mene_aux_documents(
    web, connecte, monkeypatch
):
    monkeypatch.setattr(invitations, "lire",
                        lambda i: _invitation(statut="soumise"))
    r = web.get("/entree?i=inv1")
    assert r.status_code == 302
    assert "/documents" in r.headers["Location"]


def test_entree_reste_rendue_pendant_une_panne(web, connecte, monkeypatch):
    monkeypatch.setattr(invitations, "lire", _lire_qui_leve)
    r = web.get("/entree?i=inv1")
    assert r.status_code == 200
    with web.session_transaction() as s:
        assert s.get("inv_id") == "inv1"


def test_entree_sans_session_rend_la_page(web):
    assert web.get("/entree").status_code == 200


# ── App Check : jamais destructeur sur /session ──────────────────────────


def test_app_check_ne_bloque_pas_la_creation_de_session(app):
    """App Check est levé sur /session pour ne pas détruire une invitation dont le lien est déjà consommé."""
    from flask import request as rq

    from client import security as psec

    with app.test_request_context("/session", method="POST"):
        # Le routage précède before_request : l'endpoint est déjà résolu.
        assert rq.endpoint == "portail.creer_session"
        assert psec.verify_app_check() is None


def test_app_check_reste_applique_sur_le_renvoi(app, monkeypatch):
    """App Check reste appliqué sur /api/renvoi (non authentifié, émet un courriel)."""
    from client import security as psec

    monkeypatch.setitem(
        app.config, "RECAPTCHA_ENTERPRISE_SITE_KEY", "site-key"
    )
    with app.test_request_context("/api/renvoi", method="POST"):
        with pytest.raises(Exception) as info:
            psec.verify_app_check()
        assert "401" in str(info.value)
