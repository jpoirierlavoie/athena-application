"""Folder delete route and confirmation modal: entity-per-row audit trail, Rule 8 htmx redirects, and subtree safety."""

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
    import routes.documents as rd

from flask import Flask  # noqa: E402


@pytest.fixture()
def web(monkeypatch):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(rd.documents_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(
        rd, "get_folder",
        lambda did, fid: {"id": fid, "name": "Pièces", "parent_folder_id": None},
    )
    return client


@pytest.fixture()
def trail(monkeypatch):
    """Capture le registre des suppressions."""
    events: list = []
    monkeypatch.setattr(
        rd, "record_deletion",
        lambda entity_type, entity_id, **kw: events.append(
            {"type": entity_type, "id": entity_id, **kw}
        ),
    )
    return events


def _rapport(documents=(), folders=(), moved=0) -> dict:
    return {
        "documents": [dict(d) for d in documents],
        "folders": [dict(f) for f in folders],
        "moved": moved,
    }


# ── Le contrat de journalisation ───────────────────────────────────────────


def test_un_evenement_par_entite_supprimee(web, trail, monkeypatch):
    """Un événement record_deletion par entité supprimée."""
    rapport = _rapport(
        documents=[
            {"id": "a", "display_name": "Requête", "category": "procédure"},
            {"id": "b", "display_name": "Annexe", "category": "pièce"},
        ],
        folders=[{"id": "f1", "name": "Pièces"}, {"id": "f2", "name": "Annexes"}],
    )
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (True, "", rapport))

    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})
    assert reponse.status_code == 302
    assert [e["type"] for e in trail] == ["document", "document", "folder", "folder"]
    assert {e["id"] for e in trail} == {"a", "b", "f1", "f2"}
    docs = [e for e in trail if e["type"] == "document"]
    assert docs[0]["title"] == "Requête" and docs[0]["status"] == "procédure"
    assert all(e["dossier_id"] == "d1" for e in trail)


def test_le_deplacement_ne_journalise_que_les_dossiers(web, trail, monkeypatch):
    rapport = _rapport(folders=[{"id": "f1", "name": "Pièces"}], moved=3)
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (True, "", rapport))

    web.post("/documents/folders/f1/delete",
             data={"dossier_id": "d1", "contents": "move"})
    assert [e["type"] for e in trail] == ["folder"]
    assert trail[0]["status"] == ""


def test_un_echec_qui_n_a_rien_detruit_ne_journalise_rien(web, trail, monkeypatch):
    monkeypatch.setattr(
        rd, "delete_folder",
        lambda *a, **k: (False, "Le dossier a été conservé — réessayez.", _rapport()),
    )
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})
    assert trail == []
    # La branche sans JS rebondit désormais avec ?erreur= au lieu de laisser
    # tomber l'erreur en silence.
    assert reponse.status_code == 302
    assert "erreur=" in reponse.headers["Location"]


def test_un_echec_PARTIEL_journalise_ce_qui_est_deja_parti(web, trail, monkeypatch):
    """Une suppression partielle en mode delete journalise les entités déjà détruites."""
    rapport = _rapport(documents=[
        {"id": "a", "display_name": "Requête", "category": "procédure"},
        {"id": "b", "display_name": "Annexe", "category": "pièce"},
    ])
    monkeypatch.setattr(
        rd, "delete_folder",
        lambda *a, **k: (
            False,
            "2 fichier(s) supprimé(s), puis : Erreur. Le dossier a été conservé.",
            rapport,
        ),
    )
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})

    assert [e["id"] for e in trail] == ["a", "b"]
    assert all(e["type"] == "document" for e in trail)
    assert trail[0]["title"] == "Requête"
    # Le dossier de tête, lui, tient toujours : rien à journaliser pour lui.
    assert not [e for e in trail if e["type"] == "folder"]
    # Et l'écran dit l'échec, pas un succès.
    from urllib.parse import unquote_plus

    cible = unquote_plus(reponse.headers["Location"])
    assert "erreur=" in reponse.headers["Location"]
    assert "2 fichier(s) supprimé(s)" in cible
    assert "message=" not in reponse.headers["Location"]


def test_l_echec_htmx_rebondit_au_lieu_de_rendre_un_422(web, trail, monkeypatch):
    """Rule 8: les refus htmx redirigent en 2xx vers le navigateur avec ?erreur=."""
    monkeypatch.setattr(
        rd, "delete_folder", lambda *a, **k: (False, "Trop de fichiers.", _rapport()),
    )
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"},
                       headers={"HX-Request": "true"})
    from urllib.parse import unquote_plus

    assert reponse.status_code == 302
    assert "Trop de fichiers." in unquote_plus(reponse.headers["Location"])
    # Et jamais un 4xx : htmx le laisserait tomber sans rien échanger.
    assert reponse.status_code < 400


# ── Le mode transmis au modèle ─────────────────────────────────────────────


@pytest.mark.parametrize("envoye", ["delete", "move", "", "true", "recursive"])
def test_le_mode_du_formulaire_est_transmis_tel_quel(web, trail, monkeypatch, envoye):
    vus: list = []

    # Transmet le décompte annoncé par le dialogue s'il est présent.
    def faux_delete(dossier_id, folder_id, *, contents="move",
                    expected_documents=None, expected_folders=None):
        vus.append((contents, expected_documents, expected_folders))
        return True, "", _rapport(folders=[{"id": folder_id, "name": "X"}])

    monkeypatch.setattr(rd, "delete_folder", faux_delete)
    web.post("/documents/folders/f1/delete",
             data={"dossier_id": "d1", "contents": envoye})
    assert vus == [(envoye, None, None)]


# ── Décompte et empreinte annoncés ───────────────────────────────────────


def test_le_decompte_annonce_est_transmis_au_modele(web, trail, monkeypatch):
    vus: list = []

    def faux_delete(dossier_id, folder_id, **kwargs):
        vus.append(kwargs)
        return True, "", _rapport(folders=[{"id": folder_id, "name": "X"}])

    monkeypatch.setattr(rd, "delete_folder", faux_delete)
    web.post("/documents/folders/f1/delete", data={
        "dossier_id": "d1", "contents": "delete",
        "expected_documents": "23", "expected_folders": "4",
    })
    assert vus == [{"contents": "delete", "expected_documents": 23,
                    "expected_folders": 4}]


def test_l_empreinte_annoncee_est_transmise_au_modele(web, trail, monkeypatch):
    """Le dialogue transmet le décompte et l'empreinte du sous-arbre pour détecter un échange concurrent."""
    vus: list = []

    def faux_delete(dossier_id, folder_id, **kwargs):
        vus.append(kwargs)
        return True, "", _rapport(folders=[{"id": folder_id, "name": "X"}])

    monkeypatch.setattr(rd, "delete_folder", faux_delete)
    empreinte = "0123456789abcdef" * 4
    web.post("/documents/folders/f1/delete", data={
        "dossier_id": "d1", "contents": "delete",
        "expected_documents": "3", "expected_folders": "0",
        "expected_fingerprint": empreinte,
    })
    assert vus == [{"contents": "delete", "expected_documents": 3,
                    "expected_folders": 0, "expected_fingerprint": empreinte}]


@pytest.mark.parametrize("champ, valeur", [
    ("expected_documents", "abc"), ("expected_documents", "-1"),
    ("expected_folders", "²"), ("expected_folders", "1" * 12),
    ("expected_fingerprint", ""), ("expected_fingerprint", "ab" * 31),
    ("expected_fingerprint", "AB" * 32), ("expected_fingerprint", "zz" * 32),
])
def test_un_decompte_illisible_refuse_sans_rien_toucher(
    web, trail, monkeypatch, champ, valeur,
):
    monkeypatch.setattr(rd, "delete_folder",
                        lambda *a, **k: pytest.fail("suppression appelée"))
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete",
                             champ: valeur},
                       headers={"HX-Request": "true"})
    from urllib.parse import unquote_plus

    assert reponse.status_code == 302
    assert "Rien n'a été supprimé" in unquote_plus(reponse.headers["Location"])
    assert trail == []


def test_le_refus_du_modele_sur_un_decompte_perime_parait_dans_la_banniere(
    web, trail, monkeypatch,
):
    from models import folder as folder_model

    message = folder_model.SUBTREE_CHANGED.format(
        documents=2, ds="s", folders=0, fs="")
    monkeypatch.setattr(rd, "delete_folder",
                        lambda *a, **k: (False, message, _rapport()))
    reponse = web.post("/documents/folders/f1/delete", data={
        "dossier_id": "d1", "contents": "delete",
        "expected_documents": "1", "expected_folders": "0",
    }, headers={"HX-Request": "true"})
    from urllib.parse import unquote_plus

    assert reponse.status_code == 302
    assert "a changé depuis l'affichage" in unquote_plus(reponse.headers["Location"])
    assert trail == []


def test_le_message_annonce_ce_qui_a_disparu(web, trail, monkeypatch):
    rapport = _rapport(
        documents=[{"id": "a", "display_name": "R", "category": "autre"}],
        folders=[{"id": "f1", "name": "P"}, {"id": "f2", "name": "A"}],
    )
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (True, "", rapport))
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})
    from urllib.parse import unquote_plus

    cible = unquote_plus(reponse.headers["Location"])
    assert "2 dossiers et 1 fichier supprimés" in cible


def test_le_message_du_deplacement_dit_le_nombre_deplace(web, trail, monkeypatch):
    rapport = _rapport(folders=[{"id": "f1", "name": "P"}], moved=3)
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (True, "", rapport))
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "move"})
    from urllib.parse import unquote_plus

    cible = unquote_plus(reponse.headers["Location"])
    assert "3 fichiers déplacés vers le dossier parent" in cible


def test_le_message_dit_les_fichiers_que_le_stockage_n_a_pas_effaces(
    web, trail, monkeypatch,
):
    rapport = _rapport(
        documents=[{"id": "a", "display_name": "R", "category": "autre"},
                   {"id": "b", "display_name": "S", "category": "autre"}],
        folders=[{"id": "f1", "name": "P"}],
    )
    rapport["orphaned_files"] = 2
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (True, "", rapport))
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})
    from urllib.parse import unquote_plus

    cible = unquote_plus(reponse.headers["Location"])
    assert "1 dossier et 2 fichiers supprimés" in cible
    assert "Le stockage n'a pas pu effacer 2 fichiers" in cible
    assert len(trail) == 3


def test_un_refus_apres_la_phase_des_fichiers_dit_aussi_les_orphelins(
    web, trail, monkeypatch,
):
    """La bannière d'erreur mentionne les fichiers déjà orphelins si la transaction des dossiers refuse."""
    rapport = _rapport(documents=[{"id": "a", "display_name": "R",
                                   "category": "autre"}])
    rapport["orphaned_files"] = 1
    monkeypatch.setattr(rd, "delete_folder", lambda *a, **k: (
        False, "Le contenu de ce dossier a changé pendant la suppression.",
        rapport))
    reponse = web.post("/documents/folders/f1/delete",
                       data={"dossier_id": "d1", "contents": "delete"})
    erreur = _erreur(reponse)
    assert "a changé pendant la suppression" in erreur
    assert "Le stockage n'a pas pu effacer 1 fichier" in erreur
    assert len(trail) == 1


# ── Le dialogue, rendu RÉELLEMENT ──────────────────────────────────────────


@pytest.fixture()
def rendu(monkeypatch):
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.jinja_env.globals["ms"] = _ms
    app.jinja_env.globals["csrf_token"] = lambda: "jeton-test"
    app.register_blueprint(rd.documents_bp)
    return app


def _browser(rendu, folders) -> str:
    with rendu.test_request_context("/documents/?dossier_id=d1"):
        from flask import render_template

        return render_template(
            "documents/_browser.html", documents=[], folders=folders,
            breadcrumb=[], dossier_id="d1", folder_id=None,
            category_filter="", search="", sort_by="created_at",
            category_labels={}, valid_categories=(), pagination=None,
            erreur="", message="",
        )


def _dossier_ligne(**over) -> dict:
    base = {"id": "f1", "name": "Pièces", "_item_count": 2,
            "_subtree_documents": 23, "_subtree_folders": 4}
    base.update(over)
    return base


def test_le_dialogue_offre_les_deux_gestes_avec_le_decompte(rendu):
    html = _browser(rendu, [_dossier_ligne()])
    assert "23 fichier" in html and "4 sous-dossier" in html
    assert "Déplacer les fichiers" in html
    assert "Tout supprimer" in html
    assert 'name="contents" value="move"' in html
    assert 'name="contents" value="delete"' in html
    assert 'name="recursive"' not in html
    # Deux formulaires DISTINCTS : rien ne dépend de l'inclusion du bouton
    # soumetteur par HTMX, et le repli sans JS reste exact.
    assert html.count('action="/documents/folders/f1/delete"') == 2


def test_les_deux_formulaires_renvoient_le_decompte_annonce(rendu):
    html = _browser(rendu, [_dossier_ligne()])
    assert html.count('name="expected_documents" value="23"') == 2
    assert html.count('name="expected_folders" value="4"') == 2


def test_les_deux_formulaires_renvoient_l_empreinte_annoncee(rendu):
    empreinte = "0123456789abcdef" * 4
    html = _browser(rendu, [_dossier_ligne(_subtree_fingerprint=empreinte)])
    assert html.count(f'name="expected_fingerprint" value="{empreinte}"') == 2
    # Un index en échec n'a pas d'empreinte : le champ est omis (les zéros
    # du décompte refusent déjà un dossier qui n'est pas vraiment vide).
    html = _browser(rendu, [_dossier_ligne()])
    assert 'name="expected_fingerprint"' not in html

def test_un_dossier_vide_renvoie_un_decompte_nul(rendu):
    html = _browser(rendu, [{"id": "f1", "name": "Pièces", "_item_count": 0}])
    assert 'name="expected_documents" value="0"' in html
    assert 'name="expected_folders" value="0"' in html

def test_le_formulaire_de_renommage_porte_la_version_affichee(rendu):
    html = _browser(rendu, [_dossier_ligne(etag="e-42")])
    assert 'name="expected_etag" value="e-42"' in html
    # Un dossier sans etag envoie une chaîne vide (models/concurrency).
    html = _browser(rendu, [_dossier_ligne()])
    assert 'name="expected_etag" value=""' in html

def test_un_dossier_systeme_ne_propose_pas_le_renommage(rendu):
    html = _browser(rendu, [_dossier_ligne(_system=True, name="Projets")])
    assert "Renommer" not in html
    assert "dossier de l'application" in html
    # Il reste téléchargeable et supprimable — la décision du juriste.
    assert "Télécharger (zip)" in html and "Supprimer" in html
    html = _browser(rendu, [_dossier_ligne()])
    assert "Renommer" in html


def test_un_dossier_vide_n_offre_qu_un_geste(rendu):
    html = _browser(rendu, [_dossier_ligne(_subtree_documents=0,
                                           _subtree_folders=0,
                                           _item_count=0)])
    assert "Ce dossier est vide." in html
    assert "Tout supprimer" not in html
    assert "Déplacer les fichiers" not in html
    assert 'name="contents" value="delete"' not in html
    assert html.count('action="/documents/folders/f1/delete"') == 1


def test_un_dossier_de_sous_dossiers_vides_ne_menace_aucun_fichier(rendu):
    html = _browser(rendu, [_dossier_ligne(_subtree_documents=0,
                                           _subtree_folders=2)])
    assert "2 sous-dossiers vides" in html
    assert 'name="contents" value="delete"' not in html

def test_le_decompte_absent_ne_propose_jamais_la_suppression(rendu):
    html = _browser(rendu, [{"id": "f1", "name": "Pièces", "_item_count": 0}])
    assert 'name="contents" value="delete"' not in html

def test_la_banniere_de_message_se_rend(rendu):
    with rendu.test_request_context("/documents/?dossier_id=d1"):
        from flask import render_template

        html = render_template(
            "documents/_browser.html", documents=[], folders=[],
            breadcrumb=[], dossier_id="d1", folder_id=None,
            category_filter="", search="", sort_by="created_at",
            category_labels={}, valid_categories=(), pagination=None,
            erreur="", message="2 dossiers et 23 fichiers supprimés",
        )
    assert "2 dossiers et 23 fichiers supprimés" in html


# ── Renommer sur le vrai modèle ──────────────────────────────────────────


@pytest.fixture()
def web_reel(monkeypatch):
    """La route ET le modèle réels, au-dessus du faux Firestore partagé."""
    from models import folder as folder_model
    from tests._fake_firestore import install

    store = install(monkeypatch, folder_model)
    store.seed("dossiers/d1", {"id": "d1"})
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(rd.documents_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client, store


def _erreur(reponse) -> str:
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(reponse.headers["Location"]).query).get("erreur", [""])[0]


def test_un_renommage_sur_une_page_perimee_est_refuse_dans_la_banniere(web_reel):
    from models import concurrency

    client, store = web_reel
    store.seed("folders/f1", {"id": "f1", "dossier_id": "d1", "name": "Pièces",
                              "parent_folder_id": None, "etag": "neuf"})
    reponse = client.post("/documents/folders/f1/rename", data={
        "dossier_id": "d1", "new_name": "Autre", "expected_etag": "ancien",
    }, headers={"HX-Request": "true"})
    assert reponse.status_code == 302
    assert _erreur(reponse) == concurrency.STALE_ETAG_ERROR
    assert store.peek("folders/f1")["name"] == "Pièces"

    reponse = client.post("/documents/folders/f1/rename", data={
        "dossier_id": "d1", "new_name": "Autre", "expected_etag": "neuf",
    })
    assert _erreur(reponse) == ""
    assert store.peek("folders/f1")["name"] == "Autre"

def test_renommer_un_dossier_systeme_est_refuse_meme_par_un_post_fabrique(web_reel):
    client, store = web_reel
    store.seed("folders/p", {"id": "p", "dossier_id": "d1", "name": "Projets",
                             "parent_folder_id": None, "system_role": "projets"})
    reponse = client.post("/documents/folders/p/rename",
                          data={"dossier_id": "d1", "new_name": "Brouillons"})
    assert "dossier système" in _erreur(reponse)
    assert store.peek("folders/p")["name"] == "Projets"

def test_le_navigateur_marque_le_dossier_systeme_herite(web_reel):
    client, store = web_reel
    base = {"dossier_id": "d1", "parent_folder_id": None}
    store.seed("folders/leg", {"id": "leg", "name": "Projets", **base})
    store.seed("folders/pc", {"id": "pc", "name": "Pièces", **base})
    folders = rd.list_folders("d1", parent_folder_id=None)
    rd._attach_folder_counts(folders, "d1")
    flags = {f["id"]: f["_system"] for f in folders}
    assert flags == {"leg": True, "pc": False}


def test_un_projets_reste_a_la_racine_n_est_plus_systeme_une_fois_projets_sous_interne(
    web_reel, rendu,
):
    """Un « Projets » non estampillé resté à la racine devient ordinaire une fois le rôle présent sous « Interne »."""
    from models import folder as folder_model

    client, store = web_reel
    interne = folder_model.system_folder_id("d1", "interne")
    projets = folder_model.system_folder_id("d1", "projets")
    store.seed(f"folders/{interne}", {
        "id": interne, "dossier_id": "d1", "name": "Travaux",
        "parent_folder_id": None, "system_role": "interne", "etag": "e-i"})
    store.seed(f"folders/{projets}", {
        "id": projets, "dossier_id": "d1", "name": "Projets",
        "parent_folder_id": interne, "system_role": "projets", "etag": "e-p"})
    store.seed("folders/reste", {
        "id": "reste", "dossier_id": "d1", "name": "Projets",
        "parent_folder_id": None, "etag": "e-r"})

    folders = rd.list_folders("d1", parent_folder_id=None)
    rd._attach_folder_counts(folders, "d1")
    flags = {f["id"]: f["_system"] for f in folders}
    assert flags == {interne: True, "reste": False}

    ligne = next(f for f in folders if f["id"] == "reste")
    html = _browser(rendu, [ligne])
    assert "Renommer" in html
    assert "dossier de l'application" not in html
    html = _browser(rendu, [next(f for f in folders if f["id"] == interne)])
    assert "Renommer" not in html

    reponse = client.post("/documents/folders/reste/rename", data={
        "dossier_id": "d1", "new_name": "Projets (ancien)", "expected_etag": "e-r",
    })
    assert _erreur(reponse) == ""
    assert store.peek("folders/reste")["name"] == "Projets (ancien)"
    assert store.peek(f"folders/{projets}")["name"] == "Projets"

def test_sans_index_le_navigateur_juge_sur_le_niveau_affiche(web_reel, monkeypatch):
    from models import folder as folder_model

    _client, store = web_reel
    store.seed("folders/reste", {
        "id": "reste", "dossier_id": "d1", "name": "Projets",
        "parent_folder_id": None})
    folders = rd.list_folders("d1", parent_folder_id=None)

    def _panne(*_a, **_k):
        raise RuntimeError("index indisponible")

    monkeypatch.setattr(folder_model, "subtree_index", _panne)
    rd._attach_folder_counts(folders, "d1")
    assert folders[0]["_system"] is True
    assert folders[0]["_item_count"] == 0

def test_un_echange_pendant_le_dialogue_est_refuse_de_bout_en_bout(web_reel, monkeypatch):
    client, store = web_reel
    monkeypatch.setattr(rd, "record_deletion", lambda *a, **k: None)
    base = {"dossier_id": "d1", "category": "autre"}
    store.seed("folders/f1", {"id": "f1", "dossier_id": "d1", "name": "Pièces",
                              "parent_folder_id": None})
    store.seed("documents/annonce", {"id": "annonce", "folder_id": "f1", **base})
    store.seed("documents/ailleurs", {"id": "ailleurs", "folder_id": None, **base})
    folders = rd.list_folders("d1", parent_folder_id=None)
    rd._attach_folder_counts(folders, "d1")
    ligne = next(f for f in folders if f["id"] == "f1")

    store.external_write("documents/annonce",
                         {"id": "annonce", "folder_id": None, **base})
    store.external_write("documents/ailleurs",
                         {"id": "ailleurs", "folder_id": "f1", **base})

    reponse = client.post("/documents/folders/f1/delete", data={
        "dossier_id": "d1", "contents": "delete",
        "expected_documents": str(ligne["_subtree_documents"]),
        "expected_folders": str(ligne["_subtree_folders"]),
        "expected_fingerprint": ligne["_subtree_fingerprint"],
    }, headers={"HX-Request": "true"})

    assert ligne["_subtree_documents"] == 1
    assert "a changé depuis l'affichage" in _erreur(reponse)
    assert store.peek("documents/ailleurs")["folder_id"] == "f1"
    assert store.peek("folders/f1") is not None


def test_un_classement_concurrent_pendant_la_suppression_parait_dans_la_banniere(
    web_reel, monkeypatch,
):
    client, store = web_reel
    monkeypatch.setattr(rd, "record_deletion", lambda *a, **k: None)
    base = {"dossier_id": "d1", "category": "autre"}
    store.seed("folders/f1", {"id": "f1", "dossier_id": "d1", "name": "Pièces",
                              "parent_folder_id": None})
    store.seed("documents/dedans", {"id": "dedans", "folder_id": "f1", **base})
    store.seed("documents/glisse", {"id": "glisse", "folder_id": None, **base})
    fired = []

    def _hook(info):
        if not fired and any(p.startswith("documents/") for _k, p in info.ops):
            fired.append(True)
            store.external_write("documents/glisse",
                                 {"id": "glisse", "folder_id": "f1", **base})

    store.add_commit_hook(_hook)
    reponse = client.post("/documents/folders/f1/delete", data={
        "dossier_id": "d1", "contents": "move",
    }, headers={"HX-Request": "true"})

    assert fired and reponse.status_code == 302
    assert "a changé pendant la suppression" in _erreur(reponse)
    assert store.peek("folders/f1") is not None
    assert store.peek("documents/glisse")["folder_id"] == "f1"
    assert store.peek("documents/dedans")["folder_id"] == "f1"
