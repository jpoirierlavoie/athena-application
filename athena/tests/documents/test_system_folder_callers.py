"""System folder callers (gabarits, note d'honoraires, Réception): role-based lookup and fail-closed refusals."""

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import routes.doc_templates as dt
    import routes.documents as rd
    import routes.invoices as ri
    import services.gabarit_champs as champs
    import services.gabarits as sg
    import services.note_honoraires as nh
    from models import folder as folder_model

from flask import Flask  # noqa: E402
from markupsafe import escape  # noqa: E402

SYSTEM_FOLDER = {"id": "sys-projets", "name": "Projets", "system_role": "projets"}
FACTURES_FOLDER = {"id": "sys-factures", "name": "Factures",
                   "system_role": "factures"}


@pytest.fixture()
def web():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(dt.doc_templates_bp)
    app.register_blueprint(ri.invoices_bp)
    app.register_blueprint(rd.documents_bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


# ── Génération depuis un gabarit ───────────────────────────────────────────


@pytest.fixture()
def gabarit(monkeypatch):
    monkeypatch.setattr(dt, "get_template", lambda tid: {
        "id": "t1", "name": "Lettre", "placeholders": [], "category": "autre",
        "version": 1,
    })
    # Slot and value reads live in services/gabarit_champs (re-exported by services.gabarits).
    monkeypatch.setattr(champs, "get_dossier",
                        lambda did: {"id": "d1", "file_number": "2026-001"})
    monkeypatch.setattr(champs, "cabinet_dict", lambda: {})
    monkeypatch.setattr(dt, "get_template_bytes", lambda tid: b"docx")
    monkeypatch.setattr(sg, "fill_docx", lambda data, values, **kw: b"rempli")
    events: list = []
    monkeypatch.setattr(dt, "log_template_event",
                        lambda event, **kw: events.append((event, kw)))
    return events


def test_a_generation_without_projets_is_refused_never_saved_at_the_root(
    web, gabarit, monkeypatch,
):
    monkeypatch.setattr(sg, "ensure_system_folder",
                        lambda did, role: (None, [folder_model.READ_ERROR]))
    monkeypatch.setattr(sg, "upload_document",
                        lambda **kw: pytest.fail("enregistré hors de « Projets »"))

    reponse = web.post("/gabarits/generer",
                       data={"template_id": "t1", "dossier_id": "d1"},
                       headers={"HX-Request": "true"})

    assert reponse.status_code == 200
    assert str(escape(folder_model.READ_ERROR)) in reponse.get_data(as_text=True)
    assert ("generation_failed", {
        "template_id": "t1", "dossier_id": "d1", "reason": "projets_unavailable",
    }) in gabarit


def test_a_generation_files_into_the_system_folder_by_role(web, gabarit, monkeypatch):
    roles = []

    def _ensure(did, role):
        roles.append((did, role))
        return SYSTEM_FOLDER, []

    saved = {}

    def _upload(**kw):
        saved.update(kw)
        return {"id": "doc1"}, []

    monkeypatch.setattr(sg, "ensure_system_folder", _ensure)
    monkeypatch.setattr(sg, "upload_document", _upload)

    reponse = web.post("/gabarits/generer",
                       data={"template_id": "t1", "dossier_id": "d1"})

    assert reponse.status_code == 302
    assert roles == [("d1", folder_model.SYSTEM_ROLE_PROJETS)]
    assert saved["metadata"]["folder_id"] == "sys-projets"
    assert saved["user_id"] == "u1"


def test_a_generation_resolves_the_uid_before_writing_the_folder(
    web, gabarit, monkeypatch,
):
    """Unusable session uid is refused before creating « Projets »."""
    with web.session_transaction() as s:
        s["user_id"] = "unknown"
    monkeypatch.setattr(sg, "ensure_system_folder",
                        lambda *a: pytest.fail("dossier « Projets » écrit"))
    monkeypatch.setattr(sg, "upload_document",
                        lambda **kw: pytest.fail("document enregistré"))
    reponse = web.post("/gabarits/generer",
                       data={"template_id": "t1", "dossier_id": "d1"},
                       headers={"HX-Request": "true"})
    assert reponse.status_code == 200


# ── Note d'honoraires ─────────────────────────────────────────────────────


@pytest.fixture()
def facture(monkeypatch):
    monkeypatch.setattr(nh, "get_invoice_with_items_strict", lambda iid: ({
        "id": "i1", "status": "envoyée", "dossier_id": "d1", "client_id": "",
        "invoice_number": "2026-F031", "dossier_file_number": "2026-001",
    }, []))
    monkeypatch.setattr(nh, "get_active_template", lambda kind: {
        "id": "t9", "name": "Note", "placeholders": [], "version": 1,
        "kind": kind})
    # Service reads dossier strictly.
    monkeypatch.setattr(nh, "get_dossier_strict",
                        lambda did: {"id": "d1", "file_number": "2026-001"})
    monkeypatch.setattr(nh, "cabinet_dict", lambda: {})
    monkeypatch.setattr(nh, "build_invoice_context", lambda *a, **k: SimpleNamespace(
        values={}, conditions={},
        rows={"ligne_honoraire": [], "ligne_debours_tx": [], "ligne_debours_ntx": []},
    ))
    monkeypatch.setattr(nh, "template_file_bytes", lambda template: b"docx")
    monkeypatch.setattr(nh, "fill_docx", lambda *a, **k: b"rempli")
    events: list = []
    monkeypatch.setattr(nh, "log_template_event",
                        lambda event, **kw: events.append((event, kw)))
    return events


def test_a_note_without_factures_is_refused_never_saved_at_the_root(
    web, facture, monkeypatch,
):
    roles = []

    def _unavailable(did, role):
        roles.append(role)
        return None, [folder_model.READ_ERROR]

    monkeypatch.setattr(sg, "ensure_system_folder", _unavailable)
    monkeypatch.setattr(sg, "upload_document",
                        lambda **kw: pytest.fail("note enregistrée hors de « Factures »"))

    reponse = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})

    assert reponse.status_code == 200
    assert str(escape(folder_model.READ_ERROR)) in reponse.get_data(as_text=True)
    assert roles == [folder_model.SYSTEM_ROLE_FACTURES]
    assert any(e == "generation_failed" and kw.get("reason") == "factures_unavailable"
               for e, kw in facture)


def test_a_note_without_factures_and_no_reason_says_factures(
    web, facture, monkeypatch,
):
    """The folder model gave no reason of its own: the refusal names the
    folder the note needed — « Factures », never « Projets »."""
    monkeypatch.setattr(sg, "ensure_system_folder", lambda did, role: (None, []))
    monkeypatch.setattr(sg, "upload_document",
                        lambda **kw: pytest.fail("note enregistrée hors de « Factures »"))

    reponse = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})

    body = reponse.get_data(as_text=True)
    assert reponse.status_code == 200
    assert str(escape(sg.FACTURES_UNAVAILABLE)) in body
    assert "Projets" not in body


def test_a_note_files_into_the_system_folder_by_role(web, facture, monkeypatch):
    roles = []
    saved = {}

    def _ensure(did, role):
        roles.append((did, role))
        return FACTURES_FOLDER, []

    def _upload(**kw):
        saved.update(kw)
        return {"id": "doc1", "display_name": "Note"}, []

    monkeypatch.setattr(sg, "ensure_system_folder", _ensure)
    monkeypatch.setattr(sg, "upload_document", _upload)

    reponse = web.post("/factures/i1/note-docx")

    assert reponse.status_code == 302
    assert roles == [("d1", folder_model.SYSTEM_ROLE_FACTURES)]
    assert saved["metadata"]["folder_id"] == "sys-factures"
    # Filed under the SESSION's uid (the web passes request_uid), and
    # linked to its invoice with the fingerprint of what it printed.
    assert saved["user_id"] == "u1"
    assert saved["generated_from_invoice"]["invoice_id"] == "i1"
    assert len(saved["generated_from_invoice"]["fingerprint"]) == 64


# ── Aucun appelant ne connaît plus les dossiers système par leur NOM ──────


def test_a_note_resolves_the_uid_before_writing_the_folder(
    web, facture, monkeypatch,
):
    """Unusable session uid is refused before creating « Mandat › Factures »."""
    with web.session_transaction() as s:
        s["user_id"] = "unknown"
    monkeypatch.setattr(sg, "ensure_system_folder",
                        lambda *a: pytest.fail("dossier « Factures » écrit"))
    monkeypatch.setattr(sg, "upload_document",
                        lambda **kw: pytest.fail("note enregistrée"))
    reponse = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})
    assert reponse.status_code == 200


def test_no_caller_finds_a_system_folder_by_name_any_more():
    """System folder lookups use ROLE everywhere in routes/ and services/ (no name-based lookup)."""
    import pathlib

    athena = pathlib.Path(__file__).resolve().parent.parent.parent
    offenders = []
    for package in ("routes", "services", "mcp"):
        for path in sorted((athena / package).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "get_or_create_folder(" in text:
                offenders.append(str(path.relative_to(athena)))
    assert offenders == []
    assert sg.ensure_system_folder is folder_model.ensure_system_folder
    assert not hasattr(dt, "ensure_system_folder")
    assert not hasattr(ri, "ensure_system_folder")
    assert nh.save_generated is sg.save_generated
