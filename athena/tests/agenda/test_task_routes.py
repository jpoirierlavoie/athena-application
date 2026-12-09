"""Task web routes: unresolvable dossier_id refuses at 200 (HTMX); blank dossier stores None ("Général")."""

import os
import sys
from datetime import datetime, timezone
from unittest import mock

import pytest
from markupsafe import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from flask import Flask  # noqa: E402

with mock.patch("google.cloud.firestore.Client"):
    import dav.sync as dav_sync
    import routes.tasks as tasks_routes
    from models import dossier as dossier_model
    from models import task as task_model

from tests._fake_firestore import install  # noqa: E402
from tz import to_mtl  # noqa: E402
from utils.icons import ms  # noqa: E402

UTC = timezone.utc
NOT_FOUND = (
    "Dossier introuvable. Choisissez un dossier existant, ou laissez le "
    "champ vide pour classer la tâche dans « Général »."
)


@pytest.fixture
def db(monkeypatch):
    modules = [m for n, m in sorted(sys.modules.items())
               if (n.startswith("models.") or n == "dav.sync")
               and getattr(m, "db", None) is not None]
    return install(monkeypatch, *modules)


@pytest.fixture
def bumps(monkeypatch):
    """Records DAV bump/tombstone/relocate calls across route and dav.sync seams."""
    seen = []
    for module in (tasks_routes, dav_sync):
        for name, fn in (("bump_ctag", seen.append),
                         ("record_tombstone", lambda *a: seen.append(a)),
                         ("remove_tombstone", lambda *a: seen.append(a))):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, fn)
    return seen


@pytest.fixture
def client(db):
    app = Flask(__name__, template_folder="../../templates")
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms,
                                 csp_nonce="n")
    app.jinja_env.filters.update(to_mtl=to_mtl, jsattr=lambda v: v)
    app.register_blueprint(tasks_routes.tasks_bp)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = "u"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return c


@pytest.fixture
def dossier_id(db):
    doc, errors = dossier_model.create_dossier({
        "file_number": "2026-001", "title": "Tremblay c. Lavoie",
        "clients": [{"id": "p1", "name": "Jean Tremblay",
                     "roles": ["demandeur"]}],
    })
    assert errors == [], errors
    return doc["id"]


def _form(dossier_id, **over) -> dict:
    base = {"dossier_id": dossier_id, "dossier_display": "2026-001",
            "title": "Déposer la réponse", "description": "Premier",
            "priority": "normale", "status": "à_faire", "category": "autre"}
    base.update(over)
    return base


def _tasks(db) -> dict:
    return db.peek_collection("tasks")


# ── Création ────────────────────────────────────────────────────────────


def test_create_refuses_an_unresolvable_dossier(client, db, bumps):
    resp = client.post("/taches/", data=_form("parti"))
    assert resp.status_code == 200
    assert str(escape(NOT_FOUND)) in resp.get_data(as_text=True)
    assert _tasks(db) == {}
    assert bumps == []


def test_create_with_a_real_dossier_files_it_there(client, db, bumps,
                                                   dossier_id):
    resp = client.post("/taches/", data=_form(dossier_id))
    assert resp.status_code == 302
    (stored,) = _tasks(db).values()
    assert stored["dossier_id"] == dossier_id
    assert stored["dossier_file_number"] == "2026-001"
    assert stored["dossier_title"] == "Tremblay c. Lavoie"
    assert bumps == [f"dossier:{dossier_id}"]


def test_an_empty_dossier_is_still_general_and_stored_none(client, db, bumps):
    """Blank dossier stays "Général" and stores None."""
    resp = client.post("/taches/", data=_form(""))
    assert resp.status_code == 302
    (stored,) = _tasks(db).values()
    assert stored["dossier_id"] is None
    assert stored["dossier_file_number"] == "" and stored["dossier_title"] == ""
    assert bumps == ["general"]


# ── Modification ────────────────────────────────────────────────────────


def _seed(db, dossier_id) -> dict:
    doc, errors = task_model.create_task({
        "dossier_id": dossier_id, "title": "Déposer la réponse",
        "description": "Premier"})
    assert errors == [], errors
    return doc


def test_update_refuses_an_unresolvable_dossier(client, db, bumps, dossier_id):
    task = _seed(db, dossier_id)
    before = db.peek(f"tasks/{task['id']}")
    resp = client.post(f"/taches/{task['id']}", data={
        **_form("parti", description="Changé"),
        "expected_etag": task["etag"]})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert str(escape(NOT_FOUND)) in html
    assert db.peek(f"tasks/{task['id']}") == before
    assert bumps == [], "a refused edit must not touch any DAV collection"
    assert f'name="expected_etag" value="{task["etag"]}"' in html


def test_update_to_general_is_still_a_deliberate_move(client, db, bumps,
                                                      dossier_id):
    task = _seed(db, dossier_id)
    resp = client.post(f"/taches/{task['id']}", data={
        **_form(""), "expected_etag": task["etag"]})
    assert resp.status_code == 302
    stored = db.peek(f"tasks/{task['id']}")
    assert stored["dossier_id"] is None
    assert (f"dossier:{dossier_id}", task["id"]) in bumps
    assert "general" in bumps
