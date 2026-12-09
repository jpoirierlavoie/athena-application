"""Réception — versement restreint, traitement de lot et pastille."""

import hashlib
import io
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

with mock.patch("google.cloud.firestore.Client"):
    import routes.reception as rc

from flask import Flask  # noqa: E402


_TEMPLATES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "templates"
)


@pytest.fixture()
def web():
    # template_folder set so the partie-search partial renders.
    app = Flask(__name__, template_folder=_TEMPLATES)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    from utils.icons import ms as _ms
    app.jinja_env.globals["ms"] = _ms
    app.register_blueprint(rc.reception_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


def _entree(**over) -> dict:
    base = {
        "objet": "submissions/inv1/b1/files/001_piece.pdf",
        "name": "piece.pdf", "size_declared": 100, "size_gcs": 100,
        "content_type": "application/pdf",
        "sha512": "cafe" * 32, "etat": "reçu", "divergence": None,
    }
    base.update(over)
    return base


def _manifeste(*fichiers) -> dict:
    return {"batch": "b1", "invitation_id": "inv1",
            "files": list(fichiers), "etat_lot": "soumis"}

_OCTETS_PDF = b"%PDF-1.4 data"
_SHA_PDF = hashlib.sha512(_OCTETS_PDF).hexdigest()


def _blob_quarantaine(octets=_OCTETS_PDF, size=None):
    """Blob GCS mocké avec lecture en flux."""
    blob = mock.MagicMock()
    blob.size = len(octets) if size is None else size
    blob.open.return_value.__enter__.return_value = io.BytesIO(octets)
    return blob


# ── Pré-contrôle du versement (restriction au vocabulaire actuel) ────────


def test_versable_pdf_recu():
    assert rc._versable(_entree()) is True


@pytest.mark.parametrize("nom", [
    "archive.zip", "courriel.eml", "message.msg", "classeur.xls",
    "classeur.xlsx", "photo.heic", "video.mp4", "diapos.pptx",
])
def test_versable_nouveaux_types(nom):
    assert rc._versable(_entree(name=nom)) is True


def test_versable_gros_fichier_200mo():
    # ≤ 200 Mo : versement par copie côté serveur sans transit RAM.
    assert rc._versable(_entree(name="archive.zip",
                                size_gcs=130 * 1024 * 1024)) is True
    assert rc._versable(_entree(size_gcs=200 * 1024 * 1024)) is True

@pytest.mark.parametrize("entree", [
    _entree(name="classeur.xlsm"),
    _entree(name="page.html"),
    _entree(name="dessin.svg"),
    _entree(size_gcs=201 * 1024 * 1024),
    _entree(name="archive.zip", size_gcs=201 * 1024 * 1024),
    _entree(size_gcs=0),
    _entree(etat="versé"),
    _entree(etat="refusé"),
    _entree(etat="manquant"),
])
def test_versable_refuse(entree):
    assert rc._versable(entree) is False


# ── Verser ───────────────────────────────────────────────────────────────


def _dossier():
    return {"id": "d1", "file_number": "2026-001", "title": "Tremblay c. Lavoie"}


def test_verser_ingere_avec_provenance(web, monkeypatch):
    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    ecrits = []
    monkeypatch.setattr(rc, "_ecrire_manifeste",
                        lambda i, b, m: ecrits.append(m))
    blob = _blob_quarantaine()
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: ({"id": "f-portail", "system_role": role}, []))
    ingest = mock.Mock(return_value=({"id": "doc9"}, []))
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post(
        "/reception/lots/inv1/b1/fichiers/0/verser",
        data={"dossier_id": "d1", "category": "pièce", "display_name": ""},
    )
    assert reponse.status_code == 302
    assert "message=" in reponse.headers["Location"]

    args = ingest.call_args.args
    assert args[0] is blob
    assert args[1] == "d1" and args[2] == "2026-001"
    assert args[3] == "piece.pdf" and args[5] == "u1"
    metadata = args[4]
    assert metadata["tags"] == ["portail"]
    portail = ingest.call_args.kwargs["portail"]
    assert portail["portail_invitation_id"] == "inv1"
    assert portail["portail_sha512"] == _SHA_PDF
    assert portail["portail_lot"]
    assert not any(k.startswith("portail_") for k in metadata)
    assert "description" not in metadata, "la description reste au juriste"
    assert metadata["folder_id"] == "f-portail"
    blob.download_as_bytes.assert_not_called()
    assert manifeste["files"][0]["etat"] == "versé"
    assert ecrits

@pytest.mark.parametrize("parent, tree, chemin", [
    ("f-correspondance", [
        {"id": "f-correspondance", "name": "Correspondance", "parent_folder_id": None},
        {"id": "f-portail", "name": "Reçus du portail", "parent_folder_id": "f-correspondance"},
    ], "Correspondance › Reçus du portail"),
    ("f-autres", [
        {"id": "f-autres", "name": "Autres", "parent_folder_id": None},
        {"id": "f-portail", "name": "Reçus du portail", "parent_folder_id": "f-autres"},
    ], "Autres › Reçus du portail"),
    (None, [], "Reçus du portail"),
    ("f-inconnu", RuntimeError("boom"), "Reçus du portail"),
])
def test_verser_nomme_le_chemin_du_dossier_de_reception(
    web, monkeypatch, parent, tree, chemin,
):
    from urllib.parse import parse_qs, urlparse

    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    bucket = mock.Mock()
    bucket.blob.return_value = _blob_quarantaine()
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "ensure_system_folder", lambda d, role: ({
        "id": "f-portail", "name": "Reçus du portail",
        "system_role": role, "parent_folder_id": parent,
    }, []))
    if isinstance(tree, Exception):
        monkeypatch.setattr(rc, "list_dossier_folders", mock.Mock(side_effect=tree))
    else:
        monkeypatch.setattr(rc, "list_dossier_folders", lambda d: tree)
    monkeypatch.setattr(rc, "ingest_blob_as_document",
                        mock.Mock(return_value=({"id": "doc9"}, [])))

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1", "category": "pièce"})
    assert reponse.status_code == 302
    message = parse_qs(urlparse(reponse.headers["Location"]).query)["message"][0]
    assert message == f"Fichier versé au dossier 2026-001 (dossier « {chemin} »)."


@pytest.mark.parametrize("categorie, du_juriste", [
    ("pièce", False),
    ("autre", True),
    ("jugement", True),
])
def test_verser_seule_une_categorie_deplacee_est_un_choix_du_juriste(
    web, monkeypatch, categorie, du_juriste,
):
    """Le versement présélectionne « pièce » : seul un changement hors défaut marque un choix du juriste."""
    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    bucket = mock.Mock()
    bucket.blob.return_value = _blob_quarantaine()
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: ({"id": "f-portail", "system_role": role}, []))
    ingest = mock.Mock(return_value=({"id": "doc9"}, []))
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post(
        "/reception/lots/inv1/b1/fichiers/0/verser",
        data={"dossier_id": "d1", "category": categorie, "display_name": ""},
    )
    assert reponse.status_code == 302
    assert ingest.call_args.args[4]["category"] == categorie
    assert ingest.call_args.kwargs["lawyer_set_category"] is du_juriste


def test_verser_refuse_un_uid_de_session_inutilisable_avant_toute_ecriture(
    web, monkeypatch
):
    """Un uid inutilisable (ex. « unknown ») est refusé avant toute ouverture de blob ou écriture de dossier."""
    from utils import storage_identity as si

    with web.session_transaction() as s:
        s["user_id"] = "unknown"
    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "_bucket",
                        lambda: pytest.fail("ouvert la quarantaine"))
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda *a: pytest.fail("créé le dossier Reçus"))
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert reponse.status_code == 302
    assert "erreur=" in reponse.headers["Location"]
    from urllib.parse import parse_qs, urlparse
    erreur = parse_qs(urlparse(reponse.headers["Location"]).query)["erreur"]
    assert erreur == [si.INVALID_UID_MESSAGE]
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"


def test_verser_non_versable_refuse_sans_ingestion(web, monkeypatch):
    manifeste = _manifeste(_entree(name="classeur.xlsm"))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert reponse.status_code == 302
    assert "erreur=" in reponse.headers["Location"]
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"


def test_verser_deja_traite_refuse(web, monkeypatch):
    monkeypatch.setattr(rc, "_lire_manifeste",
                        lambda i, b: _manifeste(_entree(etat="versé")))
    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert "erreur=" in reponse.headers["Location"]


def test_verser_refuse_blob_regonfle_sans_lecture(web, monkeypatch):
    # Fraîcheur : _versable juge la taille figée au manifeste.
    manifeste = _manifeste(_entree())
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    blob = _blob_quarantaine(size=201 * 1024 * 1024)
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict", lambda d: _dossier())
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert "erreur=" in reponse.headers["Location"]
    blob.open.assert_not_called()
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"


def test_verser_refuse_divergence_sha512(web, monkeypatch):
    # Intégrité probante : la description du document cite l'empreinte du
    # manifeste — des octets qui ne la confirment pas ne sont jamais versés.
    # Le recalcul se fait EN FLUX (l'objet peut faire 200 Mo).
    manifeste = _manifeste(_entree())
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    blob = _blob_quarantaine()
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict", lambda d: _dossier())
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert "erreur=" in reponse.headers["Location"]
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"


# ── Télécharger (redirection URL signé) ──────────────────────────────────


def _preparer_telechargement(monkeypatch, entree):
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: _manifeste(entree))
    blob = mock.Mock()
    blob.exists.return_value = True
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    captures: dict = {}
    monkeypatch.setattr(
        rc, "sign_blob_url",
        lambda b, params, expiry_minutes=15: captures.update(params=params)
        or "https://signed.example/quarantaine",
    )
    return captures


def test_telecharger_redirige_vers_un_url_signe(web, monkeypatch):
    # Plafond App Engine de 32 Mo : redirection vers URL signé (Content-Disposition attachment).
    captures = _preparer_telechargement(monkeypatch, _entree())
    reponse = web.get("/reception/lots/inv1/b1/fichiers/0")
    assert reponse.status_code == 302
    assert reponse.headers["Location"] == "https://signed.example/quarantaine"
    disposition = captures["params"]["response-content-disposition"]
    assert disposition.startswith('attachment; filename="piece.pdf"')
    assert captures["params"]["response-content-type"] == "application/pdf"


def test_telecharger_nom_falsifie_nettoye(web, monkeypatch):
    # Le nom d'origine reste VERBATIM dans le manifeste (valeur probante) —
    # les caractères de contrôle sont retirés AU POINT D'USAGE seulement.
    captures = _preparer_telechargement(
        monkeypatch, _entree(name="pi\r\nece.pdf"),
    )
    reponse = web.get("/reception/lots/inv1/b1/fichiers/0")
    assert reponse.status_code == 302
    assert '"piece.pdf"' in captures["params"]["response-content-disposition"]


def test_telecharger_echec_de_signature_degrade_en_erreur(web, monkeypatch):
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: _manifeste(_entree()))
    blob = mock.Mock()
    blob.exists.return_value = True
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "sign_blob_url",
                        mock.Mock(side_effect=RuntimeError("iam down")))
    reponse = web.get("/reception/lots/inv1/b1/fichiers/0")
    assert reponse.status_code == 302
    assert "erreur=" in reponse.headers["Location"]


# ── Refuser + traiter le lot ─────────────────────────────────────────────


def test_refuser_marque_le_fichier(web, monkeypatch):
    manifeste = _manifeste(_entree())
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/refuser")
    assert "message=" in reponse.headers["Location"]
    assert manifeste["files"][0]["etat"] == "refusé"


def test_traiter_bloque_si_fichier_recu(web, monkeypatch):
    monkeypatch.setattr(
        rc, "_lire_manifeste",
        lambda i, b: _manifeste(_entree(etat="versé"), _entree()),
    )
    bucket = mock.Mock()
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    reponse = web.post("/reception/lots/inv1/b1/traiter")
    assert "erreur=" in reponse.headers["Location"]
    bucket.copy_blob.assert_not_called()


def _bucket_traiter(monkeypatch, freres=()):
    """Mock bucket: files/ objects to purge, source JSONs, sibling scan."""
    fichiers_restants = [mock.Mock(), mock.Mock()]
    sources = {}

    def _blob(nom):
        src = sources.setdefault(nom, mock.Mock())
        src.exists.return_value = not nom.startswith("archive/")
        return src

    def _list(prefix=""):
        if prefix.endswith("files/"):
            return fichiers_restants
        # Sibling scan over submissions/{inv}/ — envelope.json of OTHER lots.
        return [mock.Mock(name=n, **{"name": n}) for n in freres]

    bucket = mock.Mock()
    bucket.blob.side_effect = _blob
    bucket.list_blobs.side_effect = _list
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    return bucket, sources, fichiers_restants


def test_traiter_archive_et_purge(web, monkeypatch):
    manifeste = _manifeste(_entree(etat="versé"), _entree(etat="refusé"))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    bucket, sources, fichiers_restants = _bucket_traiter(monkeypatch)
    statuts = []
    monkeypatch.setattr(rc.pi, "maj_statut",
                        lambda i, s: statuts.append((i, s)) or True)

    reponse = web.post("/reception/lots/inv1/b1/traiter")
    assert "message=" in reponse.headers["Location"]
    assert manifeste["etat_lot"] == "traité"
    copies = [c.args for c in bucket.copy_blob.call_args_list]
    assert {c[2] for c in copies} == {
        "archive/inv1/b1/envelope.json", "archive/inv1/b1/manifeste.json",
    }
    for nom, src in sources.items():
        if not nom.startswith("archive/"):
            src.delete.assert_called_once()
    for restant in fichiers_restants:
        restant.delete.assert_called_once()
    assert statuts == [("inv1", "traitée")]


def test_traiter_ne_ferme_pas_avec_un_lot_frere(web, monkeypatch):
    # A second submitted batch of the same invitation must keep statut « soumise ».
    manifeste = _manifeste(_entree(etat="versé"))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    _bucket_traiter(monkeypatch,
                    freres=("submissions/inv1/b2/envelope.json",))
    maj = mock.Mock()
    monkeypatch.setattr(rc.pi, "maj_statut", maj)

    reponse = web.post("/reception/lots/inv1/b1/traiter")
    assert "message=" in reponse.headers["Location"]
    assert "examiner" in reponse.headers["Location"]
    maj.assert_not_called()


def test_traiter_reprend_un_lot_deja_archive(web, monkeypatch):
    # Recover from archive/ when a prior attempt failed after archiving.
    import json as _json
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: None)
    manifeste = _manifeste(_entree(etat="versé"))
    manifeste["etat_lot"] = "traité"

    def _blob(nom):
        b = mock.Mock()
        b.exists.return_value = nom == "archive/inv1/b1/manifeste.json"
        b.download_as_bytes.return_value = _json.dumps(manifeste).encode()
        return b

    bucket = mock.Mock()
    bucket.blob.side_effect = _blob
    bucket.list_blobs.return_value = []
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    statuts = []
    monkeypatch.setattr(rc.pi, "maj_statut",
                        lambda i, s: statuts.append((i, s)) or True)

    reponse = web.post("/reception/lots/inv1/b1/traiter")
    assert "message=" in reponse.headers["Location"]
    bucket.copy_blob.assert_not_called()
    assert statuts == [("inv1", "traitée")]


def test_traiter_ne_journalise_que_la_classe_jamais_le_nom_du_client(
    web, monkeypatch, caplog,
):
    """Un échec de purge ou d'archivage journalise la classe d'exception sans nom de fichier ni trace."""
    import logging

    from google.api_core import exceptions as gexc

    objet = "submissions/inv1/b1/files/001_Passeport Tremblay.pdf"
    manifeste = _manifeste(_entree(objet=objet, name="Passeport Tremblay.pdf",
                                   etat="versé"))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    bucket, _sources, fichiers_restants = _bucket_traiter(monkeypatch)
    fichiers_restants[0].delete.side_effect = gexc.ServiceUnavailable(
        f"503 DELETE {objet}")
    maj = mock.Mock()
    monkeypatch.setattr(rc.pi, "maj_statut", maj)
    caplog.set_level(logging.DEBUG)

    reponse = web.post("/reception/lots/inv1/b1/traiter")

    assert "erreur=" in reponse.headers["Location"]
    bucket.copy_blob.assert_not_called()
    maj.assert_not_called()
    lignes = [(r.getMessage(), r.exc_info) for r in caplog.records
              if r.name == rc.logger.name]
    assert lignes == [("reception: lot archive failed: ServiceUnavailable",
                       None)]
    for r in caplog.records:
        textes = (r.getMessage(), repr(r.exc_info or ""), r.exc_text or "",
                  repr(getattr(r, "json_fields", "")))
        assert not any("Tremblay" in t for t in textes), r


def test_verser_avertit_si_le_manifeste_ne_peut_etre_ecrit(web, monkeypatch):
    # The document IS in the dossier but the quarantine state still says
    # « reçu » — a plain success message would invite a duplicate ingest.
    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste",
                        mock.Mock(side_effect=RuntimeError("gcs down")))
    blob = _blob_quarantaine()
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict", lambda d: _dossier())
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: ({"id": "f-portail", "system_role": role}, []))
    monkeypatch.setattr(rc, "ingest_blob_as_document",
                        mock.Mock(return_value=({"id": "doc9"}, [])))

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1"})
    assert "erreur=" in reponse.headers["Location"]
    assert "seconde+fois" in reponse.headers["Location"].replace("%20", "+") \
        or "seconde" in reponse.headers["Location"]

def test_verser_refuse_quand_le_dossier_systeme_est_indisponible(web, monkeypatch):
    from models import folder as folder_model

    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste",
                        lambda i, b, m: pytest.fail("manifeste réécrit"))
    bucket = mock.Mock()
    bucket.blob.return_value = _blob_quarantaine()
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: (None, [folder_model.READ_ERROR]))
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)

    reponse = web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                       data={"dossier_id": "d1", "category": "pièce"})
    assert reponse.status_code == 302
    from urllib.parse import parse_qs, urlparse
    erreur = parse_qs(urlparse(reponse.headers["Location"]).query)["erreur"][0]
    assert folder_model.READ_ERROR in erreur
    assert "quarantaine" in erreur
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"


# ── Pastille (cache + fail-open) ─────────────────────────────────────────


def test_compteur_reception_cache_et_fail_open(monkeypatch):
    rc._badge_cache.update(at=0.0, n=None)
    compte = mock.Mock(return_value=3)
    monkeypatch.setattr(rc.pi, "compter_soumises", compte)
    assert rc.compteur_reception() == 3
    assert rc.compteur_reception() == 3
    assert compte.call_count == 1

    rc._badge_cache.update(at=0.0)
    compte.return_value = None
    assert rc.compteur_reception() is None
    rc._badge_cache.update(at=0.0, n=None)


# ── Fenêtre d'archive (détail d'une invitation traitée) ──────────────────


def test_archive_modal_affiche_fichiers_et_choix(web, monkeypatch):
    inv = {"id": "inv1", "email": "client@exemple.com", "statut": "traitée",
           "display_label": "Dossier 2026-001",
           "soumissions": [{"batch": "b1", "files_count": 2}]}
    monkeypatch.setattr(rc.pi, "lire_invitation", lambda i: inv)
    manifeste = {"files": [
        {"name": "requete.pdf", "size_gcs": 2048, "content_type": "application/pdf",
         "sha512": "ab" * 32, "etat": "versé", "verse_dossier": "2026-001",
         "verse_nom": "Requête introductive"},
        {"name": "photo.heic", "size_gcs": 500, "content_type": "image/heic",
         "sha512": "cd" * 32, "etat": "refusé"},
    ]}
    monkeypatch.setattr(rc, "_lire_manifeste_archive", lambda i, b: manifeste)

    html = web.get("/reception/invitations/inv1/archive").get_data(as_text=True)
    assert "Dossier 2026-001" in html
    assert "requete.pdf" in html and ("ab" * 32) in html
    assert "versé · dossier 2026-001" in html
    assert "photo.heic" in html and "refusé" in html
    assert "Requête introductive" in html
    assert 'id="reception-modal"' not in html


def test_archive_modal_invitation_inconnue(web, monkeypatch):
    monkeypatch.setattr(rc.pi, "lire_invitation", lambda i: None)
    html = web.get("/reception/invitations/fantome/archive").get_data(as_text=True)
    assert "impossible" in html.lower()


def test_archive_modal_lot_sans_manifeste(web, monkeypatch):
    inv = {"id": "inv1", "email": "c@e.com", "statut": "révoquée",
           "display_label": "X", "soumissions": []}
    monkeypatch.setattr(rc.pi, "lire_invitation", lambda i: inv)
    html = web.get("/reception/invitations/inv1/archive").get_data(as_text=True)
    assert "Aucune transmission" in html

def test_archive_manifeste_prefere_archive_puis_submissions(monkeypatch):
    lus = []

    class _Blob:
        def __init__(self, nom, existe):
            self._nom, self._existe = nom, existe

        def exists(self):
            lus.append(self._nom)
            return self._existe

        def download_as_bytes(self):
            return b'{"files": [{"name": "a.pdf"}]}'

    bucket = mock.Mock()
    bucket.blob.side_effect = lambda nom: _Blob(
        nom, nom.startswith("archive/"))
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    m = rc._lire_manifeste_archive("inv1", "b1")
    assert m["files"][0]["name"] == "a.pdf"
    assert lus[0] == "archive/inv1/b1/manifeste.json"


# ── Sélecteur de client (autocomplétion + soumission) ────────────────────


def test_partie_search_min_chars(web):
    reponse = web.get("/reception/partie-search?q=a")
    assert reponse.status_code == 200
    assert "au moins 2" in reponse.get_data(as_text=True)


def test_partie_search_renvoie_lignes(web, monkeypatch):
    monkeypatch.setattr(rc, "list_parties", lambda search=None: [
        {"id": "p1", "contact_role": "client",
         "email": "jean@exemple.com", "first_name": "Jean", "last_name": "Tremblay"},
    ])
    monkeypatch.setattr(rc, "display_name", lambda p: "Jean Tremblay")
    html = web.get("/reception/partie-search?q=tre").get_data(as_text=True)
    assert 'data-partie-id="p1"' in html
    assert 'data-partie-name="Jean Tremblay"' in html
    assert 'data-partie-email="jean@exemple.com"' in html


def test_inviter_submit_transmet_partie_et_nom(web, monkeypatch):
    monkeypatch.setattr(rc, "get_dossier", lambda d: None)
    monkeypatch.setattr(rc, "get_partie",
                        lambda p: {"id": "p1"} if p == "p1" else None)
    captures = {}

    def _emettre(type_, email, **kw):
        captures.update(email=email, **kw)
        return {"id": "inv9"}, [], ""

    monkeypatch.setattr(rc.emission, "emettre_invitation", _emettre)
    with mock.patch("flask_wtf.csrf.validate_csrf", return_value=None):
        reponse = web.post("/reception/inviter", data={
            "email": "jean@exemple.com", "partie_id": "p1",
            "client_name": "Jean Tremblay", "display_label": "Dossier X",
            "jours": "30", "langue": "fr",
        })
    assert reponse.status_code == 302
    assert captures["partie_id"] == "p1"
    assert captures["client_name"] == "Jean Tremblay"


def test_inviter_submit_ignore_partie_inconnue(web, monkeypatch):
    monkeypatch.setattr(rc, "get_dossier", lambda d: None)
    monkeypatch.setattr(rc, "get_partie", lambda p: None)
    captures = {}

    def _emettre(type_, email, **kw):
        captures.update(**kw)
        return {"id": "inv9"}, [], ""

    monkeypatch.setattr(rc.emission, "emettre_invitation", _emettre)
    with mock.patch("flask_wtf.csrf.validate_csrf", return_value=None):
        web.post("/reception/inviter", data={
            "email": "jean@exemple.com", "partie_id": "fantome",
            "client_name": "Jean", "display_label": "Dossier X",
            "langue": "fr",
        })
    # id non résolu → ignoré, jamais bloquant ; le nom manuel subsiste.
    assert captures["partie_id"] is None
    assert captures["client_name"] == "Jean"

def _verser_capture(web, monkeypatch, *, nom_client="piece.pdf",
                    nom_tape=""):
    manifeste = _manifeste(_entree(sha512=_SHA_PDF, name=nom_client))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste", lambda i, b, m: None)
    bucket = mock.Mock()
    bucket.blob.return_value = _blob_quarantaine()
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "get_dossier_strict",
                        lambda d: _dossier() if d == "d1" else None)
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: ({"id": "f-portail", "system_role": role}, []))
    ingest = mock.Mock(return_value=({"id": "doc9"}, []))
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)
    web.post("/reception/lots/inv1/b1/fichiers/0/verser",
             data={"dossier_id": "d1", "category": "pièce",
                   "display_name": nom_tape})
    return ingest.call_args.args[4]


def test_verser_ne_retouche_jamais_le_nom_que_le_juriste_a_tape(
    web, monkeypatch,
):
    metadata = _verser_capture(web, monkeypatch,
                               nom_tape="  Pièce <A> du client  ")
    assert metadata["display_name"] == "Pièce <A> du client"

def test_verser_nom_du_client_par_defaut_toujours_acceptable(
    web, monkeypatch,
):
    """Le nom dérivé du fichier client reste admissible même s'il contenait des chevrons."""
    from models import document as document_model

    metadata = _verser_capture(web, monkeypatch,
                               nom_client="<<a>b> rapport.pdf")
    nom = metadata["display_name"]
    assert "<" not in nom and ">" not in nom and nom
    assert document_model.record_metadata_errors(
        {"display_name": nom}) == []


def test_verser_nom_du_client_borne_au_plafond_du_modele(web, monkeypatch):
    from models import document as document_model

    metadata = _verser_capture(web, monkeypatch,
                               nom_client="n" * 400 + ".pdf")
    assert len(metadata["display_name"]) == document_model.DISPLAY_NAME_MAX

_PDF_REEL = b"%PDF-1.7\n" + b"0" * 2048
_OBJET_REEL = "submissions/inv1/b1/files/001_piece.pdf"


def _versement_reel(monkeypatch):
    """« Verser » sur les vrais modèles : un fichier à l'issue incertaine reste « reçu »."""
    from models import document as document_model
    from models import dossier as dossier_model
    from models import folder as folder_model
    from tests._fake_firestore import install
    from tests._fake_gcs import FakeBucket

    fake = install(monkeypatch, document_model, dossier_model, folder_model)
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001-0042",
                              "title": "Tremblay c. Lavoie", "status": "actif"})
    canonique, quarantaine = FakeBucket(), FakeBucket(name="q")
    monkeypatch.setattr(document_model.storage, "bucket",
                        lambda *a: canonique)
    monkeypatch.setattr(rc, "_bucket", lambda: quarantaine)
    quarantaine.put(_OBJET_REEL, _PDF_REEL, content_type="application/pdf")
    manifeste = _manifeste(_entree(
        objet=_OBJET_REEL, name="piece.pdf", size_gcs=len(_PDF_REEL),
        size_declared=len(_PDF_REEL), sha512=""))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_ecrire_manifeste",
                        lambda i, b, m: pytest.fail("manifeste réécrit"))
    return fake, quarantaine, manifeste


def _erreur(reponse) -> str:
    from urllib.parse import parse_qs, urlparse

    assert reponse.status_code == 302
    return parse_qs(urlparse(reponse.headers["Location"]).query)["erreur"][0]


def test_verser_dont_l_issue_est_inconnue_le_dit_et_garde_le_fichier(
    web, monkeypatch,
):
    """Un versement à l'issue inconnue avertit que le fichier est peut-être au dossier et garde le fichier « reçu »."""
    from security import sanitize
    from tests._ingest_faults import lose_answer_then_unreadable

    fake, quarantaine, manifeste = _versement_reel(monkeypatch)
    lose_answer_then_unreadable(fake, monkeypatch)

    erreur = _erreur(web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                              data={"dossier_id": "d1", "category": "pièce"}))

    assert "réessayer" not in erreur.lower()
    assert "n'a pas pu être confirmé" in erreur
    assert "2026-001-0042" in erreur
    assert "« Correspondance › Reçus du portail »" in erreur
    # Found there, it is REFUSED to close the lot (traiter_lot archives
    # nothing while a file is « reçu ») — never versed a second time.
    assert erreur.endswith("S'il y figure, refusez-le pour clore le lot.")
    assert sanitize(erreur, max_length=300) == erreur
    assert manifeste["files"][0]["etat"] == "reçu"
    assert _OBJET_REEL in quarantaine.objects


def test_verser_une_lecture_ratee_du_dossier_n_est_jamais_choisissez_le_dossier(
    web, monkeypatch, caplog,
):
    import logging

    from models import dossier as dossier_model
    from tests._fake_firestore import install
    from tests._ingest_faults import unreadable_documents

    fake = install(monkeypatch, dossier_model)
    fake.seed("dossiers/d1", _dossier())
    refusees = unreadable_documents(fake, monkeypatch, "dossiers/d1")
    manifeste = _manifeste(_entree(sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    monkeypatch.setattr(rc, "_bucket",
                        lambda: pytest.fail("ouvert la quarantaine"))
    ingest = mock.Mock()
    monkeypatch.setattr(rc, "ingest_blob_as_document", ingest)
    caplog.set_level(logging.INFO)

    erreur = _erreur(web.post("/reception/lots/inv1/b1/fichiers/0/verser",
                              data={"dossier_id": "d1"}))

    assert refusees["refused"] == ["dossiers/d1"]
    assert erreur == "Lecture du dossier impossible. Réessayez."
    ingest.assert_not_called()
    assert manifeste["files"][0]["etat"] == "reçu"
    lignes = [(r.getMessage(), r.exc_info) for r in caplog.records
              if r.name == rc.logger.name]
    assert lignes == [("reception: dossier read failed: RuntimeError", None)]


@pytest.mark.parametrize("panne, ligne", [
    ("relecture", "reception: quarantine blob reload failed: ServiceUnavailable"),
    ("empreinte", "reception: quarantine hash failed: ServiceUnavailable"),
    ("manifeste",
     "reception: manifest update failed after ingest: ServiceUnavailable"),
])
def test_verser_ne_journalise_que_la_classe_jamais_le_nom_du_client(
    web, monkeypatch, caplog, panne, ligne,
):
    """Les échecs de « Verser » journalisent la classe d'erreur sans trace ni nom de fichier."""
    import logging

    from google.api_core import exceptions as gexc

    objet = "submissions/inv1/b1/files/001_Passeport Tremblay.pdf"
    texte = f"503 GET {objet}"
    manifeste = _manifeste(_entree(objet=objet, name="Passeport Tremblay.pdf",
                                   sha512=_SHA_PDF))
    monkeypatch.setattr(rc, "_lire_manifeste", lambda i, b: manifeste)
    blob = _blob_quarantaine()
    if panne == "relecture":
        blob.reload.side_effect = gexc.ServiceUnavailable(texte)
    elif panne == "empreinte":
        blob.open.side_effect = gexc.ServiceUnavailable(texte)
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "_ecrire_manifeste", mock.Mock(
        side_effect=gexc.ServiceUnavailable(texte)))
    from models import dossier as dossier_model
    from tests._fake_firestore import install

    install(monkeypatch, dossier_model).seed("dossiers/d1", _dossier())
    monkeypatch.setattr(rc, "ensure_system_folder",
                        lambda d, role: ({"id": "f-portail", "system_role": role}, []))
    monkeypatch.setattr(rc, "ingest_blob_as_document",
                        mock.Mock(return_value=({"id": "doc9"}, [])))
    caplog.set_level(logging.DEBUG)

    web.post("/reception/lots/inv1/b1/fichiers/0/verser",
             data={"dossier_id": "d1"})

    lignes = [(r.getMessage(), r.exc_info) for r in caplog.records
              if r.name == rc.logger.name]
    assert lignes == [(ligne, None)]
    for r in caplog.records:
        textes = (r.getMessage(), repr(r.exc_info or ""), r.exc_text or "",
                  repr(getattr(r, "json_fields", "")))
        assert not any("Tremblay" in t for t in textes), r
