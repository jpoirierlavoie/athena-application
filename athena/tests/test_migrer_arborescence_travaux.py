"""Tests for scripts/migrer_arborescence_travaux.py (4-root folder migration)."""

import os
import sys
import uuid
from datetime import datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"), mock.patch.dict(sys.modules, {"dotenv": None}):
    import models.audit_event as audit_event
    import models.folder as folder
    import scripts.migrer_arborescence_travaux as script

from tests._fake_firestore import install  # noqa: E402

T0 = datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc)
NID = folder.node_folder_id


def _old_id(dossier_id: str, key: str) -> str:
    return str(uuid.uuid5(folder._SYSTEM_FOLDER_NAMESPACE, f"{dossier_id}:{key}"))


def _seed_old_19_tree(store, did: str = "d1") -> dict[str, str]:
    """Seed the pre-rationalization 19-folder tree for *did*."""
    nodes = [
        ("mandat", "Mandat", None, "mandat"),
        ("verifications", "Vérifications", "mandat", ""),
        ("conventions", "Conventions", "mandat", ""),
        ("factures", "Factures", "mandat", "factures"),
        ("debourses", "Déboursés", "mandat", "debourses"),
        ("procedures", "Procédures", None, ""),
        ("notification", "Notification", "procedures", ""),
        ("pieces", "Pièces", "procedures", ""),
        ("engagements", "Engagements", "procedures", ""),
        ("transcriptions", "Transcriptions", "procedures", ""),
        ("proces_verbaux", "Procès-verbaux", "procedures", ""),
        ("jugements", "Jugements", "procedures", ""),
        ("correspondance", "Correspondance", None, ""),
        ("courriels", "Courriels", "correspondance", ""),
        ("interne", "Interne", None, "interne"),
        ("projets", "Projets", "interne", "projets"),
        ("autres", "Autres", None, "autres"),
        ("portail", "Reçus du portail", "autres", "portail"),
        ("documents_client", "Documents du client", "autres", ""),
    ]
    ids: dict[str, str] = {}
    for key, name, parent_key, role in nodes:
        fid = _old_id(did, key)
        ids[key] = fid
        store.seed(
            f"folders/{fid}",
            {
                "id": fid,
                "dossier_id": did,
                "name": name,
                "parent_folder_id": ids[parent_key] if parent_key else None,
                "order": 0,
                "system_role": role,
                "created_at": T0,
                "updated_at": T0,
                "etag": f"e-{key}",
            },
        )
    return ids


@pytest.fixture
def store(monkeypatch):
    fake = install(monkeypatch, folder, audit_event, script)
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001", "status": "actif"})
    fake.seed("dossiers/d2", {"id": "d2", "file_number": "2026-002", "status": "fermé"})
    return fake


def _paths(store, did: str = "d1") -> dict[str, dict]:
    rows = {
        k: v
        for k, v in store.peek_collection("folders").items()
        if v.get("dossier_id") == did
    }

    def p(f):
        parent = rows.get(f.get("parent_folder_id") or "")
        return f"{p(parent)} / {f['name']}" if parent else f["name"]

    return {p(f): f for f in rows.values()}


def test_dry_run_writes_nothing_and_lists_stray_files(store, capsys):
    ids = _seed_old_19_tree(store, "d1")
    store.seed(
        "documents/doc-stray",
        {
            "id": "doc-stray",
            "dossier_id": "d1",
            "folder_id": ids["autres"],
            "display_name": "Contrat client égaré.pdf",
            "etag": "e-doc",
        },
    )
    before = store.peek_collection("folders")

    assert script.main(["--dossier", "d1"]) == 0
    assert store.commits == []
    assert store.peek_collection("folders") == before
    out = capsys.readouterr().out
    assert "SIMULATION" in out
    assert "renommé Travaux oui" in out
    assert "fichiers déplacés 1" in out
    assert "Autres supprimé oui" in out
    assert "doc-stray : Contrat client égaré.pdf" in out


def test_apply_migrates_19_tree_moves_stray_docs_and_deletes_autres(store, capsys):
    ids = _seed_old_19_tree(store, "d1")
    store.seed(
        "documents/doc-stray",
        {
            "id": "doc-stray",
            "dossier_id": "d1",
            "folder_id": ids["autres"],
            "display_name": "Pièce en vrac.pdf",
            "etag": "e-doc",
        },
    )
    store.seed(
        "documents/doc-eng",
        {
            "id": "doc-eng",
            "dossier_id": "d1",
            "folder_id": ids["engagements"],
            "display_name": "Engagement-1.pdf",
            "etag": "e-eng",
        },
    )

    assert script.main(["--apply", "--dossier", "d1"]) == 0

    tree = _paths(store, "d1")
    assert len(tree) == 18
    assert "Travaux" in tree and "Interne" not in tree
    assert "Travaux / Projets" in tree
    assert "Autres" not in tree
    assert "Correspondance / Reçus du portail" in tree
    assert "Correspondance / Documents du client" in tree
    assert "Correspondance / Engagements" in tree
    assert tree["Correspondance"]["system_role"] == "correspondance"
    assert tree["Travaux"]["id"] == ids["interne"]  # deterministic ID preserved
    assert tree["Travaux"]["etag"] != "e-interne"

    moved_stray = store.peek("documents/doc-stray")
    assert moved_stray["folder_id"] == ids["documents_client"]
    assert moved_stray["etag"] != "e-doc"
    assert moved_stray["updated_via"] == "script"

    # Engagement document stays attached to moved folder ID
    assert store.peek("documents/doc-eng")["folder_id"] == ids["engagements"]

    # Audit event recorded for deleted Autres
    audits = list(store.peek_collection("audit_events").values())
    assert len(audits) == 1
    assert audits[0]["entity_type"] == "folder"
    assert audits[0]["entity_id"] == ids["autres"]

    # Idempotent on second run
    store.reset_logs()
    capsys.readouterr()
    assert script.main(["--apply", "--dossier", "d1"]) == 0
    assert store.commits == []
    assert "(à jour)" in capsys.readouterr().out


def test_homonym_collision_under_correspondance_fails_closed(store, capsys):
    ids = _seed_old_19_tree(store, "d1")
    store.seed(
        "folders/custom-dc",
        {
            "id": "custom-dc",
            "dossier_id": "d1",
            "name": "Documents du client",
            "parent_folder_id": ids["correspondance"],
            "order": 0,
            "system_role": "",
            "created_at": T0,
            "updated_at": T0,
            "etag": "e-custom",
        },
    )

    assert script.main(["--apply", "--dossier", "d1"]) == 1
    out = capsys.readouterr().out
    assert "bloqué" in out
    # Autres is NOT deleted because documents_client could not move out
    assert store.peek(f"folders/{ids['autres']}") is not None
    assert store.peek(f"folders/{ids['documents_client']}")["parent_folder_id"] == ids["autres"]
