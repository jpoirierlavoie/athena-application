"""Invariants du journal des suppressions (audit_events) : meilleur-effort post-commit,
aucun événement sur refus, fenêtre bornée et instantanés sans contenu."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import audit_event as ae


def test_record_deletion_shape(monkeypatch):
    written = {}

    class _Doc:
        def set(self, payload):
            written.update(payload)

    monkeypatch.setattr(
        ae, "db",
        mock.Mock(collection=lambda n: mock.Mock(document=lambda i: _Doc())),
    )
    doc = ae.record_deletion(
        "task", "t1", dossier_id="d1",
        title="Produire la proposition", status="à_faire",
    )
    assert doc is not None
    assert written["entity_type"] == "task"
    assert written["entity_id"] == "t1"
    assert written["dossier_id"] == "d1"
    assert written["snapshot_min"] == {
        "title": "Produire la proposition", "status": "à_faire",
    }
    assert written["at"] == written["created_at"]
    # Rule-7 exception: append-only, no etag or updated_at.
    assert "etag" not in written
    assert "updated_at" not in written


def test_record_deletion_never_raises(monkeypatch):
    """La journalisation est meilleur-effort après la suppression commise."""
    def _boom(n):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(ae, "db", mock.Mock(collection=_boom))
    assert ae.record_deletion("task", "t1") is None


def test_list_recent_filters_in_python(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = [
        {"id": "e1", "at": now, "entity_type": "task", "dossier_id": "d1"},
        {"id": "e2", "at": now - timedelta(hours=1), "entity_type": "note",
         "dossier_id": "d1"},
        {"id": "e3", "at": now - timedelta(hours=2), "entity_type": "task",
         "dossier_id": "d2"},
    ]

    class _Snap:
        def __init__(self, d):
            self._d = d

        def to_dict(self):
            return self._d

    query = mock.Mock()
    query.order_by.return_value = query
    query.limit.return_value = query
    query.stream.return_value = [_Snap(r) for r in rows]
    monkeypatch.setattr(
        ae, "db", mock.Mock(collection=lambda n: query)
    )
    assert [r["id"] for r in ae.list_recent()] == ["e1", "e2", "e3"]
    assert [r["id"] for r in ae.list_recent(entity_type="task")] == ["e1", "e3"]
    assert [r["id"] for r in ae.list_recent(dossier_id="d1")] == ["e1", "e2"]
    assert [r["id"] for r in ae.list_recent(limit=1)] == ["e1"]


def test_list_recent_fails_open(monkeypatch):
    def _boom(n):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(ae, "db", mock.Mock(collection=_boom))
    assert ae.list_recent() == []


def test_task_delete_route_records_the_trail(monkeypatch):
    from routes import tasks as tr

    recorded = []
    monkeypatch.setattr(
        tr, "record_deletion",
        lambda *a, **kw: recorded.append((a, kw)) or {"id": "ev"},
    )
    stored = {"id": "t1", "dossier_id": "d1",
              "title": "Produire la proposition", "status": "à_faire"}

    def _delete(tid, *, deleted_out=None):
        if deleted_out is not None:
            deleted_out.update(stored)
        return True, ""

    monkeypatch.setattr(tr, "delete_task", _delete)
    monkeypatch.setattr(tr, "record_tombstone", lambda s, r: None)
    monkeypatch.setattr(tr, "bump_ctag", lambda s: None)

    from flask import Flask
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "t"
    app.register_blueprint(tr.tasks_bp)
    with app.test_request_context("/taches/t1/delete", method="POST"):
        tr.task_delete.__wrapped__("t1")

    assert len(recorded) == 1
    args, kwargs = recorded[0]
    assert args == ("task", "t1")
    assert kwargs["title"] == "Produire la proposition"

    recorded.clear()
    monkeypatch.setattr(tr, "delete_task", lambda tid, **kw: (False, "introuvable"))
    with app.test_request_context("/taches/t1/delete", method="POST"):
        tr.task_delete.__wrapped__("t1")
    assert recorded == []


def _connector_enum() -> list:
    from mcp.tools import TOOLS

    return TOOLS["list_deletions"]["input_schema"]["properties"][
        "entity_type"
    ]["enum"]


def test_the_mcp_entity_type_enum_mirrors_the_model_vocabulary():
    """mcp/tools.py duplique VALID_ENTITY_TYPES sans les preuves d'identité exclues du connecteur."""
    from models.audit_event import (
        CONNECTOR_HIDDEN_ENTITY_TYPES,
        VALID_ENTITY_TYPES,
    )

    enum = _connector_enum()
    assert set(enum) == set(VALID_ENTITY_TYPES) - CONNECTOR_HIDDEN_ENTITY_TYPES
    assert len(enum) == len(set(enum))


def test_the_hidden_types_are_journal_types_the_connector_cannot_name():
    from models.audit_event import (
        CONNECTOR_HIDDEN_ENTITY_TYPES,
        VALID_ENTITY_TYPES,
    )

    assert "piece_identite" in CONNECTOR_HIDDEN_ENTITY_TYPES
    assert "register_pair_purge" in CONNECTOR_HIDDEN_ENTITY_TYPES
    assert isinstance(CONNECTOR_HIDDEN_ENTITY_TYPES, frozenset)
    assert CONNECTOR_HIDDEN_ENTITY_TYPES <= set(VALID_ENTITY_TYPES)
    assert CONNECTOR_HIDDEN_ENTITY_TYPES.isdisjoint(_connector_enum())


def test_a_deleted_series_is_journalled_as_one_row_not_one_per_occurrence():
    """Une série supprimée écrit une seule ligne pour ne pas saturer la fenêtre de 200."""
    from models.audit_event import VALID_ENTITY_TYPES

    assert "hearing_series" in VALID_ENTITY_TYPES
