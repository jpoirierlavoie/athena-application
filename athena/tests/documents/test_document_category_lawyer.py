"""Protection de la catégorie choisie/confirmée par le juriste (category_set_by_lawyer) contre l'écrasement présumé."""

import os
import pathlib
import sys
from datetime import datetime, timezone
from unittest import mock

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import dav.sync as dav_sync
    import mcp.handlers as handlers
    import mcp.tools as tools
    import mcp.write_support as write_support
    from models import document as document_model
    from models import provenance

from tests._fake_firestore import install  # noqa: E402

# Imported under mocked Firestore so the db fixture patches their module-level db.
_ = (dav_sync, write_support)

UTC = timezone.utc
DT = datetime(2026, 3, 4, tzinfo=UTC)
UID = "kX9pQ2rT7vW1yZ3bD5fH8jL0nP4s"


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n in ("dav.sync", "mcp.write_support"))
            and getattr(m, "db", None) is not None]


def _doc(fake, did, **over):
    record = {**document_model._default_doc(), "id": did,
              "dossier_id": "d1", "display_name": f"Pièce {did}",
              "category": "autre", "category_source": "juriste",
              "created_at": DT, "updated_at": DT, "etag": f"e-{did}"}
    record.update(over)
    fake.seed(f"documents/{did}", record)


@pytest.fixture
def fake(monkeypatch):
    fake = install(monkeypatch, *_fake_modules())
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001",
                              "title": "Dossier", "status": "actif"})
    _doc(fake, "defaut")
    _doc(fake, "confirme", category="preuve",
         category_confirmed_by="me@cabinet.ca")
    _doc(fake, "choisi", category="jugement",
         category_set_by_lawyer=True)
    _doc(fake, "presume", category="preuve", category_source="mcp",
         category_set_by_lawyer=False)
    _doc(fake, "ancien", category="jugement")
    _doc(fake, "vide", category="")
    _doc(fake, "defaut_neuf", category="autre",
         category_set_by_lawyer=False)
    _doc(fake, "genere", category="procédure",
         category_set_by_lawyer=False)
    return fake


def _mcp_category(did, category, **extra):
    return handlers.update_document(
        {"document_id": did, "category": category, **extra})


def _refused(did, category) -> tools.ToolArgumentError:
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        _mcp_category(did, category)
    return excinfo.value


# ── The rule, pure ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("doc, lawyers", [
    ({}, False),
    ({"category_source": "juriste"}, False),
    ({"category": "autre"}, False),
    ({"category": "  autre  "}, False),
    ({"category": "", "category_source": ""}, False),
    ({"category_confirmed_by": "me@x.ca"}, True),
    ({"category": "autre",
      "category_confirmed_by": "me@x.ca"}, True),
    ({"category_confirmed_by": "   "}, False),
    # Legacy category other than upload default counts as the lawyer's.
    ({"category": "jugement"}, True),
    ({"category": "pièce", "category_source": ""}, True),
    ({"category": "procédure", "category_source": "juriste"}, True),
    ({"category_set_by_lawyer": True}, True),
    ({"category_set_by_lawyer": False,
      "category_confirmed_by": "me@x.ca"}, False),
    ({"category": "jugement",
      "category_set_by_lawyer": False}, False),
    ({"category_source": "mcp", "category_set_by_lawyer": True}, False),
    ({"category": "jugement", "category_source": "mcp"}, False),
    ({"category": "jugement", "category_source": "analyse"}, False),
    ({"category_source": "analyse",
      "category_confirmed_by": "me@x.ca"}, False),
    ({"category_set_by_lawyer": "oui"}, False),
    ({"category_set_by_lawyer": "oui",
      "category": "jugement"}, True),
])
def test_who_chose_the_category(doc, lawyers):
    assert document_model.category_set_by_lawyer(doc) is lawyers


def test_a_retired_legacy_value_is_judged_as_the_autre_it_reads_as(fake):
    """Retired « entente » and « note » migrate on read to « autre » (replaceable default)."""
    _doc(fake, "entente", category="entente")
    assert document_model.category_set_by_lawyer(
        {"category": "entente"}) is True
    assert document_model.category_set_by_lawyer(
        document_model.get_document("entente")) is False
    assert _mcp_category("entente", "preuve")["changed_fields"] == ["category"]


# ── update_document ───────────────────────────────────────────────────────


@pytest.mark.parametrize("did", ["choisi", "confirme", "ancien"])
def test_a_category_the_lawyer_chose_or_confirmed_is_refused(fake, did):
    before = fake.peek(f"documents/{did}")
    exc = _refused(did, "correspondance")
    assert "choisie ou confirmée par le juriste" in str(exc)
    assert "ou posée avant ce suivi, et tenue pour la sienne" in str(exc)
    assert "Rien n'a été modifié" in str(exc)
    assert before["category"] not in str(exc)
    assert fake.peek(f"documents/{did}") == before
    other = handlers.update_document({"document_id": did,
                                      "display_name": "Renommé"})
    assert other["changed_fields"] == ["display_name"]
    assert fake.peek(f"documents/{did}")["category"] == before["category"]


@pytest.mark.parametrize(
    "did", ["defaut", "presume", "vide", "defaut_neuf", "genere"])
def test_an_untouched_default_or_a_presumed_category_stays_claudes(fake, did):
    result = _mcp_category(did, "correspondance")
    stored = fake.peek(f"documents/{did}")
    assert stored["category"] == "correspondance"
    assert stored["category_source"] == "mcp"
    assert stored["category_set_by_lawyer"] is False
    assert result["entity"]["category_set_by_lawyer"] is False
    assert result["entity"]["category_presumee"] is True

def test_the_warning_no_longer_calls_a_default_the_lawyers_choice(fake):
    result = _mcp_category("defaut", "correspondance")
    text = " ".join(result["warnings"])
    assert "ni comme choisie ni comme confirmée" in text
    assert "PRÉSUMÉE" in text and "choix du juriste" not in text


def test_the_lawyers_choice_landing_before_the_commit_is_refused(fake, monkeypatch):
    """Model checks lawyer category inside its transaction even without an etag mismatch."""
    real = document_model.get_document_strict

    def racing(document_id):
        result = real(document_id)
        fake.external_write("documents/defaut", {
            **fake.peek("documents/defaut"), "category": "pièce",
            "category_set_by_lawyer": True})
        return result

    monkeypatch.setattr(document_model, "get_document_strict", racing)
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        _mcp_category("defaut", "correspondance", expected_etag="e-defaut")
    assert "choisie ou confirmée par le juriste" in str(excinfo.value)
    stored = fake.peek("documents/defaut")
    assert stored["category"] == "pièce" and stored["category_source"] == "juriste"


def test_list_documents_says_which_category_is_the_lawyers(fake):
    rows = {r["id"]: r for r in handlers.list_documents(
        {"dossier_id": "d1"})["items"]}
    assert {i: r["category_set_by_lawyer"] for i, r in rows.items()} == {
        "defaut": False, "confirme": True, "choisi": True, "presume": False,
        "ancien": True, "vide": False, "defaut_neuf": False, "genere": False}


# ── The web gestures that make it the lawyer's ────────────────────────────


def test_the_edit_form_changing_the_category_makes_it_the_lawyers(fake):
    doc, errors, changed = document_model.update_metadata(
        "defaut", {"category": "pièce"})
    assert errors == [] and changed is True
    stored = fake.peek("documents/defaut")
    assert stored["category_source"] == "juriste"
    assert stored["category_set_by_lawyer"] is True
    assert "choisie ou confirmée" in str(_refused("defaut", "preuve"))


def test_a_form_save_that_leaves_the_category_does_not_claim_it(fake):
    doc, errors, changed = document_model.update_metadata(
        "defaut", {"category": "autre", "display_name": "Renommé"})
    assert errors == [] and changed is True
    assert "category_set_by_lawyer" not in fake.peek("documents/defaut")
    assert _mcp_category("defaut", "preuve")["changed_fields"] == ["category"]


def test_confirming_makes_it_the_lawyers(fake):
    doc, errors = document_model.confirmer_categorie(
        "presume", "me@cabinet.ca", expected_etag="e-presume")
    assert errors == []
    assert fake.peek("documents/presume")["category_set_by_lawyer"] is True
    assert "choisie ou confirmée" in str(_refused("presume", "jugement"))

def test_the_model_refuses_the_connector_on_every_path(fake):
    with provenance.writing_via("mcp", tool="update_document"):
        doc, errors, changed = document_model.update_metadata(
            "choisi", {"category": "autre"}, source="mcp")
    assert doc is None and changed is False
    assert errors == [document_model.MCP_CATEGORY_ON_LAWYERS]
    assert "posée avant ce suivi" in document_model.MCP_CATEGORY_ON_LAWYERS


# ── Creation: the upload forms and the copy ───────────────────────────────


def _record(**kw):
    merged, errors = document_model._prepare_document_record(
        "d1", "2026-001", "lettre.pdf", ".pdf", "application/pdf", 10,
        {"category": kw.pop("category", "autre")}, UID, **kw)
    assert errors == [], errors
    return merged


def test_a_new_record_carries_the_marker_it_was_given():
    assert _record(category="pièce", lawyer_set_category=True)[
        "category_set_by_lawyer"] is True
    assert _record()["category_set_by_lawyer"] is False
    assert _record(category="pièce", category_source="mcp",
                   lawyer_set_category=True)["category_set_by_lawyer"] is False

def test_each_upload_form_is_judged_against_its_own_pre_selection():
    """Web upload pre-selects « autre » while Réception pre-selects « pièce »; only moving off pre-selection sets the marker."""
    assert document_model.UPLOAD_DEFAULT_CATEGORY == "autre"
    upload = (_ATHENA / "templates" / "documents" / "upload.html").read_text(
        encoding="utf-8")
    assert "'selected' if cat_key == 'autre'" in upload
    documents_route = (_ATHENA / "routes/documents.py").read_text(
        encoding="utf-8")
    assert "lawyer_set_category=" in documents_route
    assert "UPLOAD_DEFAULT_CATEGORY" in documents_route

    with mock.patch("google.cloud.firestore.Client"):
        import routes.reception as rc

    assert rc.VERSEMENT_DEFAULT_CATEGORY == "pièce"
    reception = (_ATHENA / "templates" / "reception" / "index.html").read_text(
        encoding="utf-8")
    assert "cle == versement_default_category %}selected" in reception
    assert 'cle == "pièce"' not in reception
    source = (_ATHENA / "routes/reception.py").read_text(encoding="utf-8")
    assert "versement_default_category=VERSEMENT_DEFAULT_CATEGORY" in source
    assert "UPLOAD_DEFAULT_CATEGORY" not in source.replace(
        "models.document.UPLOAD_DEFAULT_CATEGORY", "")


@pytest.mark.parametrize("submitted, lawyers", [
    ("pièce", False),
    ("autre", True),
    ("jugement", True),
    (None, False),
    ("", False),
])
def test_reception_counts_only_a_moved_select_as_the_lawyers(submitted, lawyers):
    with mock.patch("google.cloud.firestore.Client"):
        import routes.reception as rc

    assert rc._categorie_choisie(submitted) is lawyers


# ── An analysis the lawyer confirmed or edited is his determination ──────


def _analysed(fake, did):
    champ, errors = document_model._analyse_derivee(
        {"sous_nature": "CORR_TIERS"},
        document={"id": did, "category": "autre"})
    assert not errors, errors
    _doc(fake, did, analyse=champ, category=champ["nature_detectee"],
         category_source="analyse")


def test_confirming_an_analysis_makes_the_category_the_lawyers(fake):
    """confirmer_analyse sets category_set_by_lawyer so copies also preserve the lawyer's category."""
    _analysed(fake, "qualifie")
    doc, errors = document_model.confirmer_analyse(
        "qualifie", "me@cabinet.ca")
    assert not errors, errors
    stored = fake.peek("documents/qualifie")
    assert stored["category_set_by_lawyer"] is True
    assert document_model.category_set_by_lawyer(stored) is True


def test_editing_an_analysis_makes_the_category_the_lawyers(fake):
    _analysed(fake, "edite")
    doc, errors = document_model.update_analyse(
        "edite", {"auteur": "Un Toit en Réserve"}, par="me@cabinet.ca")
    assert not errors, errors
    assert fake.peek("documents/edite")["category_set_by_lawyer"] is True


def test_a_copy_of_a_confirmed_analysis_keeps_the_lawyers_category(
    fake, monkeypatch,
):
    _analysed(fake, "source")
    fake.seed("documents/source", {
        **fake.peek("documents/source"),
        "storage_path": "users/u/dossiers/d1/documents/source/x.pdf",
        "filename": "x.pdf", "file_type": "application/pdf"})
    document_model.confirmer_analyse("source", "me@cabinet.ca")
    bucket = mock.Mock()
    monkeypatch.setattr(document_model.storage, "bucket", lambda: bucket)
    seen = {}

    def ingest(*args, **kwargs):
        seen.update(kwargs)
        return {"id": "copie"}, []

    monkeypatch.setattr(document_model, "ingest_blob_as_document", ingest)
    copy, errors = document_model.copy_document("source", user_id=UID)
    assert not errors, errors
    assert seen["category_source"] == "juriste"
    assert seen["lawyer_set_category"] is True

def test_the_web_upload_passes_the_lawyers_choice(monkeypatch):
    from flask import Flask

    with mock.patch("google.cloud.firestore.Client"):
        import routes.documents as rd

    app = Flask(__name__)
    app.config.update(SECRET_KEY="t", TESTING=True)
    app.register_blueprint(rd.documents_bp)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = "u1"
        sess["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    # Finalizer reads dossier strictly.
    monkeypatch.setattr(rd, "get_dossier_strict",
                        lambda d: {"id": "d1", "file_number": "2026-001"})
    monkeypatch.setattr(rd.storage_identity, "request_uid", lambda: "u1")
    bucket = mock.Mock()
    bucket.blob.return_value = mock.MagicMock()
    monkeypatch.setattr(rd.storage, "bucket", lambda: bucket)
    seen = []

    def ingest(*args, **kwargs):
        seen.append(kwargs["lawyer_set_category"])
        return {"id": "doc9"}, []

    monkeypatch.setattr(rd, "ingest_blob_as_document", ingest)
    seg = "3f2b8c1e-9a4d-4c6b-8e2f-1a2b3c4d5e6f"
    for category in ("pièce", "autre"):
        response = client.post("/documents/api/finaliser", json={
            "objet": f"staging/u1/{seg}/a.pdf", "name": "a.pdf",
            "dossier_id": "d1", "category": category, "tags": "",
            "folder_id": "", "display_name": "", "document_date": ""})
        assert response.status_code == 200, response.get_data(as_text=True)
    assert seen == [True, False]
