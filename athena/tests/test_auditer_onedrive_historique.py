"""Tests for scripts.auditer_onedrive_historique (strictly read-only)."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

import pytest

ATHENA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ATHENA_DIR not in sys.path:
    sys.path.insert(0, ATHENA_DIR)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

import models.document as doc_model  # noqa: E402
import models.dossier as dossier_model  # noqa: E402
from config import Config  # noqa: E402
from scripts import auditer_onedrive_historique as audit_script  # noqa: E402
from tests._fake_firestore import install as install_fake_firestore  # noqa: E402
from tests._fake_gcs import FakeBucket  # noqa: E402
from tests.test_lot_f_features import FakeOneDrive, UID  # noqa: E402
from utils import graph_courrier  # noqa: E402


@pytest.fixture()
def audit_env(monkeypatch):
    fake_db = install_fake_firestore(
        monkeypatch, dossier_model, doc_model, audit_script
    )
    bucket = FakeBucket()
    od = FakeOneDrive()

    monkeypatch.setattr(Config, "GRAPH_TENANT_ID", "t-1")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_ID", "cid-1")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_SECRET", "csec-1")
    monkeypatch.setattr(Config, "COURRIER_UPN", "cabinet@example.ca")
    monkeypatch.setattr(Config, "COURRIER_ONEDRIVE_ROOT", "Dossiers")
    monkeypatch.setattr(
        graph_courrier,
        "jeton_courrier",
        lambda: SimpleNamespace(
            access_token="tok", expires_at_utc="2099-01-01T00:00:00Z", roles=()
        ),
    )

    methods_seen: list[str] = []
    orig_req = od.request_with_retry

    def _guarded_req(method, url, **kw):
        methods_seen.append(method.upper())
        assert method.upper() == "GET", f"Write HTTP method forbidden in audit: {method}"
        return orig_req(method, url, **kw)

    monkeypatch.setattr(graph_courrier, "_request_with_retry", _guarded_req)
    monkeypatch.setattr(audit_script.storage, "bucket", lambda *a, **k: bucket)
    return fake_db, bucket, od, methods_seen


def test_audit_classifies_all_four_outcomes_and_writes_nothing(audit_env, tmp_path):
    fake_db, bucket, od, methods_seen = audit_env

    fake_db.collection("dossiers").document("d1").set(
        {"id": "d1", "file_number": "2026-001", "title": "Tremblay", "status": "actif"}
    )
    fake_db.collection("dossiers").document("d2").set(
        {"id": "d2", "file_number": "2026-002", "title": "Lavoie", "status": "actif"}
    )

    same_bytes = b"%PDF-1.4\nidentical-bytes"
    athena_v2 = b"%PDF-1.4\nnewer-in-athena"
    od_old = b"%PDF-1.4\nolder-in-od"
    missing_od = b"%PDF-1.4\nonly-in-onedrive"
    orphan_od = b"%PDF-1.4\nunknown-dossier"

    p_same = f"users/{UID}/dossiers/d1/documents/doc1/Contrat.pdf"
    p_diff = f"users/{UID}/dossiers/d1/documents/doc2/Lettre.pdf"
    bucket.put(p_same, same_bytes)
    bucket.put(p_diff, athena_v2)

    fake_db.collection("documents").document("doc1").set(
        {
            "id": "doc1",
            "dossier_id": "d1",
            "display_name": "Contrat",
            "filename": "contrat.pdf",
            "file_size": len(same_bytes),
            "storage_path": p_same,
        }
    )
    fake_db.collection("documents").document("doc2").set(
        {
            "id": "doc2",
            "dossier_id": "d1",
            "display_name": "Lettre",
            "filename": "lettre.pdf",
            "file_size": len(athena_v2),
            "storage_path": p_diff,
        }
    )

    od.put_file_direct("Dossiers/2026-001 — Tremblay/Mandat/Contrat.pdf", same_bytes)
    od.put_file_direct("Dossiers/2026-001 — Tremblay/Correspondance/Lettre.pdf", od_old)
    od.put_file_direct("Dossiers/2026-001 — Tremblay/Procédures/Perdu.pdf", missing_od)
    od.put_file_direct("Dossiers/2025-999 — Ancien/Notes.pdf", orphan_od)

    report = audit_script.audit_onedrive_historique()
    assert report["counts"] == {
        "present_identique": 1,
        "nom_identique_contenu_different": 1,
        "absent_athena": 1,
        "dossier_inconnu_athena": 1,
        "total_onedrive_files": 4,
    }
    assert methods_seen and set(methods_seen) == {"GET"}

    # Filtered by --dossier and --json CLI flags
    json_out = tmp_path / "audit.json"
    rc = audit_script.main(["--dossier", "2026-001", "--json", str(json_out)])
    assert rc == 0
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["dossier_filter"] == "2026-001"
    assert written["counts"] == {
        "present_identique": 1,
        "nom_identique_contenu_different": 1,
        "absent_athena": 1,
        "dossier_inconnu_athena": 0,
        "total_onedrive_files": 3,
    }
    assert set(methods_seen) == {"GET"}

    # --root overrides COURRIER_ONEDRIVE_ROOT cleanly
    od.put_file_direct("ArchiveOneDrive/2026-002 — Lavoie/Preuve.pdf", same_bytes)
    p_d2 = f"users/{UID}/dossiers/d2/documents/doc3/Preuve.pdf"
    bucket.put(p_d2, same_bytes)
    fake_db.collection("documents").document("doc3").set(
        {
            "id": "doc3",
            "dossier_id": "d2",
            "display_name": "Preuve",
            "filename": "Preuve.pdf",
            "file_size": len(same_bytes),
            "storage_path": p_d2,
        }
    )
    json_root = tmp_path / "audit_root.json"
    rc_root = audit_script.main(["--root", "ArchiveOneDrive", "--json", str(json_root)])
    assert rc_root == 0
    written_root = json.loads(json_root.read_text(encoding="utf-8"))
    assert written_root["root_path"] == "ArchiveOneDrive"
    assert written_root["counts"]["present_identique"] == 1
    assert set(methods_seen) == {"GET"}
