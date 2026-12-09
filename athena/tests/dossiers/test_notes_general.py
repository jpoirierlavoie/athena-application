"""Web-route tests for standalone ("Général") notes and CTag/refusal invariants."""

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

from flask import Flask

with mock.patch("google.cloud.firestore.Client"):
    import dav.sync as dav_sync
    import routes.notes as notes_routes

UTC = timezone.utc
ATHENA_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# Route calls relocate_resource on move and imported CTag/tombstone helpers on create/delete.


@pytest.fixture()
def bumps(monkeypatch):
    recorded = []
    for module in (notes_routes, dav_sync):
        monkeypatch.setattr(module, "bump_ctag", lambda n: recorded.append(n))
    return recorded


@pytest.fixture()
def tombstones(monkeypatch):
    recorded = {"record": [], "remove": []}
    for module in (notes_routes, dav_sync):
        monkeypatch.setattr(
            module, "record_tombstone",
            lambda n, r: recorded["record"].append((n, r)),
        )
    monkeypatch.setattr(
        dav_sync, "remove_tombstone",
        lambda n, r: recorded["remove"].append((n, r)),
    )
    return recorded


@pytest.fixture()
def client(monkeypatch):
    app = Flask(__name__, template_folder=os.path.join(ATHENA_DIR, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    from utils.html_attr import jsattr
    app.jinja_env.filters["jsattr"] = jsattr
    app.jinja_env.filters["markdown"] = lambda v: v
    app.jinja_env.globals["csp_nonce"] = "test-nonce"
    from utils.icons import ms as _ms
    app.jinja_env.globals["ms"] = _ms
    from security import csrf

    app.config["WTF_CSRF_ENABLED"] = False
    csrf.init_app(app)
    app.register_blueprint(notes_routes.notes_bp)
    test_client = app.test_client()
    with test_client.session_transaction() as sess:
        sess["user_id"] = "test-user"
        sess["expires_at"] = datetime.now(UTC) + timedelta(hours=1)
    return test_client


def _post(client, **form):
    return client.post("/notes/", data={
        "title": "Veille", "content": "Corps", "category": "recherche", **form,
    })


def test_note_without_a_dossier_bumps_the_general_ctag(
    client, bumps, monkeypatch
):
    monkeypatch.setattr(
        notes_routes, "create_note",
        lambda data: ({"id": "n1", "dossier_id": data["dossier_id"]}, []),
    )
    resp = _post(client, dossier_id="")
    assert resp.status_code in (302, 303)
    assert bumps == ["general"]


def test_note_with_a_dossier_bumps_that_dossier(client, bumps, monkeypatch):
    monkeypatch.setattr(
        notes_routes, "get_dossier",
        lambda i: {"id": "d1", "file_number": "2026-001", "title": "T"},
    )
    monkeypatch.setattr(
        notes_routes, "create_note",
        lambda data: ({"id": "n1", "dossier_id": data["dossier_id"]}, []),
    )
    _post(client, dossier_id="d1")
    assert bumps == ["dossier:d1"]


def test_unknown_dossier_is_an_error_not_a_silent_general_note(
    client, bumps, monkeypatch
):
    """Unresolvable dossier_id refuses rather than silently filing under Général."""
    monkeypatch.setattr(notes_routes, "get_dossier", lambda i: None)

    def _must_not_run(_data):
        raise AssertionError("wrote a note despite an unknown dossier_id")

    monkeypatch.setattr(notes_routes, "create_note", _must_not_run)
    resp = _post(client, dossier_id="inexistant")
    assert resp.status_code == 200
    assert "Dossier introuvable" in resp.data.decode("utf-8")
    assert bumps == []


def test_enrich_distinguishes_absent_from_unresolvable(monkeypatch):
    monkeypatch.setattr(notes_routes, "get_dossier", lambda i: None)
    data, errors = notes_routes._enrich_dossier_info({"dossier_id": ""})
    assert errors == [] and data["dossier_id"] == ""
    data, errors = notes_routes._enrich_dossier_info({"dossier_id": "nope"})
    assert errors and "introuvable" in errors[0].lower()
    assert data["dossier_id"] == "nope"


def test_note_delete_records_a_tombstone(client, bumps, tombstones, monkeypatch):
    """Deletes record a DAV tombstone alongside the CTag bump."""
    def _delete(i, *, deleted_out=None):
        if deleted_out is not None:
            deleted_out.update({"id": "n1", "dossier_id": "d1"})
        return True, ""

    monkeypatch.setattr(notes_routes, "delete_note", _delete)
    resp = client.post("/notes/n1/delete", data={})
    assert resp.status_code in (302, 303)
    assert tombstones["record"] == [("dossier:d1", "n1")]
    assert bumps == ["dossier:d1"]


def test_note_move_tombstones_the_old_collection(
    client, bumps, tombstones, monkeypatch
):
    """Reassigning a note's dossier tombstones and bumps the old DAV collection."""
    monkeypatch.setattr(
        notes_routes, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "title": "T",
                   "content": "C", "category": "recherche"},
    )
    monkeypatch.setattr(
        notes_routes, "get_dossier",
        lambda i: {"id": i, "file_number": "2026-002", "title": "B"},
    )
    passed = []
    monkeypatch.setattr(
        notes_routes, "update_note",
        lambda nid, data, *, expected_etag=None: (
            passed.append(expected_etag) or ({"id": nid, **data}, [])
        ),
    )
    resp = client.post("/notes/n1", data={
        "title": "T", "content": "C", "category": "recherche",
        "dossier_id": "d2",
    })
    assert resp.status_code in (302, 303)
    assert passed == [None]
    assert tombstones["record"] == [("dossier:d1", "n1")]
    assert tombstones["remove"] == [("dossier:d2", "n1")]
    assert bumps == ["dossier:d1", "dossier:d2"]


def test_analyse_note_dossier_change_is_refused(
    client, bumps, tombstones, monkeypatch
):
    """Analyse note cannot be moved out of its dossier."""
    monkeypatch.setattr(
        notes_routes, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "is_analyse": True,
                   "title": "Théorie de la cause", "content": "C",
                   "category": "stratégie"},
    )
    monkeypatch.setattr(
        notes_routes, "get_dossier",
        lambda i: {"id": i, "file_number": "2026-002", "title": "B"},
    )

    def _must_not_run(nid, data):
        raise AssertionError("moved the analyse note")

    monkeypatch.setattr(notes_routes, "update_note", _must_not_run)
    resp = client.post("/notes/n1", data={
        "title": "Théorie de la cause", "content": "C",
        "category": "stratégie", "dossier_id": "d2",
    })
    assert resp.status_code == 200
    assert "liée à son dossier" in resp.data.decode("utf-8")
    assert bumps == [] and tombstones["record"] == []
