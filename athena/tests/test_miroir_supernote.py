"""End-to-end tests for the two-way Athena <-> Supernote To-Do mirror."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import urllib.error
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from unittest import mock

import pytest
from firebase_admin import storage as fb_storage

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from flask import Flask  # noqa: E402

with mock.patch("google.cloud.firestore.Client"):
    import models as models_pkg
    import models.document as document_model
    import models.dossier as dossier_model
    import models.folder as folder_model
    import models.hearing as hearing_model
    import models.note as note_model
    import models.protocol as protocol_model
    import models.revision as revision_model
    import models.task as task_model
    from config import Config
    from dav import sync as dav_sync
    from routes.taches_supernote import taches_supernote_bp
    from services import miroir_supernote, miroir_supernote_fichiers
    from tz import MTL
    from utils import storage_identity
    from utils.supernote_client import (
        SupernoteApiError,
        SupernoteClient,
        decode_task_link_path,
    )

from tests._fake_firestore import install as install_fake_firestore  # noqa: E402


class _FakeBlob:
    def __init__(self, store: dict[str, bytes], name: str) -> None:
        self._store = store
        self.name = name
        self.content_type = ""
        self.content_disposition = ""
        self.generation = 1

    def upload_from_file(self, stream, content_type: str = "") -> None:
        stream.seek(0)
        self._store[self.name] = stream.read()
        self.content_type = content_type

    def download_as_bytes(self) -> bytes:
        if self.name not in self._store:
            raise FileNotFoundError(self.name)
        return self._store[self.name]

    def exists(self) -> bool:
        return self.name in self._store

    def delete(self) -> None:
        self._store.pop(self.name, None)


class _FakeBucket:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self.blobs, name)


_MINIMAL_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class FakeSupernoteClient:
    """In-memory Supernote Schedule + VFS + OCR API implementing v0.30.1 semantics."""

    def __init__(self) -> None:
        self.groups: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._vfs_seq = 1000
        self.create_group_calls = 0
        self.update_group_calls = 0
        self.delete_group_calls = 0
        self.create_task_calls = 0
        self.update_task_calls = 0
        self.delete_task_calls = 0
        self.update_payloads: list[dict[str, Any]] = []
        # VFS state seeded with Supernote's root Note & Document system dirs.
        self.vfs: dict[int, dict[str, Any]] = {
            100: {"id": "100", "directoryId": "0", "fileName": "Note", "isFolder": "Y"},
            200: {"id": "200", "directoryId": "0", "fileName": "Document", "isFolder": "Y"},
        }
        self.vfs_bytes: dict[int, bytes] = {}
        self.note_statuses: dict[str, str] = {}
        self.note_transcripts: dict[str, dict[str, Any]] = {}
        self.note_metadata: dict[str, dict[str, Any]] = {}
        self.note_pdfs: dict[str, bytes] = {}
        self.upload_bytes_calls = 0
        self.delete_items_calls = 0
        self.move_items_calls = 0
        self.export_note_pdf_calls = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def list_groups(self) -> list[dict[str, Any]]:
        return [dict(g) for g in self.groups.values()]

    def create_group(self, title: str) -> str:
        self.create_group_calls += 1
        gid = self._next_id("grp")
        self.groups[gid] = {"taskListId": gid, "title": title, "isDeleted": "N"}
        return gid

    def update_group(self, task_list_id: str, title: str) -> None:
        self.update_group_calls += 1
        self.groups[task_list_id]["title"] = title

    def delete_group(self, task_list_id: str) -> bool:
        self.delete_group_calls += 1
        existed = self.groups.pop(task_list_id, None) is not None
        # Mirror real ScheduleService.delete_group cascade so tests fail loudly
        # if a non-empty list is ever deleted.
        for tid in [
            k for k, v in self.tasks.items() if v.get("taskListId") == task_list_id
        ]:
            del self.tasks[tid]
        return existed

    def list_tasks(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self.tasks.values()]

    def create_task(
        self,
        *,
        title: str,
        task_list_id: Optional[str],
        detail: str = "",
        status: str = "needsAction",
        importance: Optional[str] = None,
        due_time: int = 0,
        completed_time: int = 0,
        last_modified: Optional[int] = None,
    ) -> str:
        self.create_task_calls += 1
        tid = self._next_id("sn")
        self.tasks[tid] = {
            "taskId": tid,
            "taskListId": task_list_id,
            "title": title,
            "detail": detail,
            "status": status,
            "importance": importance,
            "dueTime": due_time if due_time > 0 else 0,
            "completedTime": completed_time if completed_time > 0 else 0,
            "links": None,
            "lastModified": last_modified or 1_000,
            "isDeleted": "N",
        }
        return tid

    def update_task(
        self,
        task_id: str,
        *,
        title: str,
        task_list_id: Optional[str],
        detail: str = "",
        status: str = "needsAction",
        importance: Optional[str] = None,
        due_time: int = 0,
        completed_time: int = 0,
        last_modified: Optional[int] = None,
    ) -> None:
        self.update_task_calls += 1
        self.update_payloads.append({
            "taskId": task_id,
            "title": title,
            "taskListId": task_list_id,
            "detail": detail,
            "status": status,
            "importance": importance,
            "dueTime": due_time,
            "completedTime": completed_time,
            "lastModified": last_modified,
        })
        existing = self.tasks[task_id]
        existing.update({
            "title": title,
            "taskListId": task_list_id,
            "detail": detail,
            "status": status,
            "importance": importance,
            "dueTime": due_time if due_time > 0 else 0,
            "completedTime": completed_time if completed_time > 0 else 0,
            "lastModified": last_modified or (existing.get("lastModified", 0) + 1),
        })

    def delete_task(self, task_id: str) -> bool:
        self.delete_task_calls += 1
        return self.tasks.pop(task_id, None) is not None

    # ── VFS & OCR simulation helpers ────────────────────────────────────

    def _next_vfs_id(self) -> int:
        self._vfs_seq += 1
        return self._vfs_seq

    def list_directory(
        self, directory_id: int | str = 0, *, page_size: int = 200
    ) -> list[dict[str, Any]]:
        target = str(int(directory_id))
        return [
            dict(item)
            for item in self.vfs.values()
            if str(item.get("directoryId")) == target
        ]

    def create_folder(self, parent_id: int | str, name: str) -> dict[str, Any]:
        pid = str(int(parent_id))
        for item in self.vfs.values():
            if item["directoryId"] == pid and item["fileName"] == name and item["isFolder"] == "Y":
                return dict(item)
        fid = self._next_vfs_id()
        entry = {"id": str(fid), "directoryId": pid, "fileName": name, "isFolder": "Y"}
        self.vfs[fid] = entry
        return dict(entry)

    def move_items(
        self,
        id_list: list[int | str],
        directory_id: int | str,
        go_directory_id: int | str,
    ) -> None:
        self.move_items_calls += 1
        dest = str(int(go_directory_id))
        for raw_id in id_list:
            iid = int(raw_id)
            if iid in self.vfs:
                self.vfs[iid]["directoryId"] = dest

    def _delete_subtree(self, item_id: int) -> None:
        children = [
            int(it["id"])
            for it in list(self.vfs.values())
            if int(it["directoryId"]) == item_id
        ]
        for cid in children:
            self._delete_subtree(cid)
        self.vfs.pop(item_id, None)
        self.vfs_bytes.pop(item_id, None)

    def delete_items(
        self, id_list: list[int | str], directory_id: int | str
    ) -> None:
        self.delete_items_calls += 1
        for raw_id in id_list:
            self._delete_subtree(int(raw_id))

    def upload_bytes(
        self, directory_id: int | str, file_name: str, data: bytes
    ) -> str:
        self.upload_bytes_calls += 1
        pid = str(int(directory_id))
        md5_hex = hashlib.md5(data, usedforsecurity=False).hexdigest()
        for existing_id, item in self.vfs.items():
            if item["directoryId"] == pid and item["fileName"] == file_name and item["isFolder"] == "N":
                item["size"] = len(data)
                item["md5"] = md5_hex
                self.vfs_bytes[existing_id] = data
                return md5_hex
        fid = self._next_vfs_id()
        self.vfs[fid] = {
            "id": str(fid),
            "directoryId": pid,
            "fileName": file_name,
            "isFolder": "N",
            "size": len(data),
            "md5": md5_hex,
            "createTime": 1_000_000,
            "updateTime": 1_000_000,
        }
        self.vfs_bytes[fid] = data
        return md5_hex

    def download_file_bytes(
        self, file_id: int | str, *, max_bytes: int = 40 * 1024 * 1024
    ) -> bytes:
        return self.vfs_bytes[int(file_id)]

    def get_processing_statuses(self, file_ids: list[int | str]) -> dict[str, str]:
        return {
            str(int(fid)): self.note_statuses.get(str(int(fid)), "COMPLETED")
            for fid in file_ids
        }

    def get_note_transcript(self, file_id: int | str) -> Optional[dict[str, Any]]:
        return self.note_transcripts.get(str(int(file_id)))

    def get_note_metadata(self, file_id: int | str) -> Optional[dict[str, Any]]:
        return self.note_metadata.get(str(int(file_id)))

    def export_note_pdf(
        self, file_id: int | str, *, max_bytes: int = 40 * 1024 * 1024
    ) -> bytes:
        self.export_note_pdf_calls += 1
        return self.note_pdfs.get(str(int(file_id)), _MINIMAL_PDF)

    def ensure_vfs_path(self, parts: list[str]) -> int:
        cur = 0
        for part in parts:
            found = next(
                (
                    int(it["id"])
                    for it in self.vfs.values()
                    if int(it["directoryId"]) == cur and it["fileName"] == part and it["isFolder"] == "Y"
                ),
                None,
            )
            if found is None:
                found = int(self.create_folder(cur, part)["id"])
            cur = found
        return cur

    def add_vfs_file(
        self,
        folder_parts: list[str],
        file_name: str,
        *,
        data: bytes = b"raw",
        md5: Optional[str] = None,
        update_time_ms: int = 1_000_000,
        create_time_ms: int = 1_000_000,
    ) -> int:
        parent_id = self.ensure_vfs_path(folder_parts)
        fid = self._next_vfs_id()
        digest = md5 or hashlib.md5(data, usedforsecurity=False).hexdigest()
        self.vfs[fid] = {
            "id": str(fid),
            "directoryId": str(parent_id),
            "fileName": file_name,
            "isFolder": "N",
            "size": len(data),
            "md5": digest,
            "createTime": create_time_ms,
            "updateTime": update_time_ms,
        }
        self.vfs_bytes[fid] = data
        return fid

    def find_vfs_dir(self, parts: list[str]) -> Optional[int]:
        cur = 0
        for part in parts:
            found = next(
                (
                    int(it["id"])
                    for it in self.vfs.values()
                    if int(it["directoryId"]) == cur and it["fileName"] == part and it["isFolder"] == "Y"
                ),
                None,
            )
            if found is None:
                return None
            cur = found
        return cur

    def list_vfs_names(self, parts: list[str]) -> list[str]:
        did = self.find_vfs_dir(parts)
        if did is None:
            return []
        return sorted(it["fileName"] for it in self.list_directory(did))


def _encode_link(file_path: str, *, page: int = 1) -> str:
    raw = json.dumps({
        "appName": "Note",
        "filePath": file_path,
        "page": page,
        "fileId": "792464944472785423",
        "pageId": "page-1",
    }).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


@pytest.fixture
def fake_bucket(monkeypatch):
    bucket = _FakeBucket()
    monkeypatch.setattr(fb_storage, "bucket", lambda *args, **kwargs: bucket)
    monkeypatch.setattr(storage_identity, "owner_uid", lambda: "test-owner-uid")
    return bucket


@pytest.fixture
def fake_db(monkeypatch, fake_bucket):
    return install_fake_firestore(
        monkeypatch,
        models_pkg,
        document_model,
        dossier_model,
        folder_model,
        hearing_model,
        note_model,
        protocol_model,
        revision_model,
        task_model,
        dav_sync,
        miroir_supernote,
        miroir_supernote_fichiers,
    )


def _create_dossier(
    file_number: str,
    *,
    title: str = "Dossier test",
    client_name: str = "Tremblay Inc.",
    status: str = "actif",
) -> dict:
    doc, errs = dossier_model.create_dossier({
        "file_number": file_number,
        "title": title,
        "clients": [{"id": "p-1", "name": client_name}],
        "status": status,
    })
    assert not errs and doc is not None
    return doc


def _group_id_by_title(sn: FakeSupernoteClient, title: str) -> str:
    return next(g["taskListId"] for g in sn.groups.values() if g["title"] == title)


# ── 1. SupernoteClient HTTP wire tests ──────────────────────────────────


class _FakeHttpResponse:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._bytes = json.dumps(body).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_client_sends_auth_headers_and_paginates_list_tasks():
    client = SupernoteClient(
        "https://supernote.poirierlavoie.ca",
        "sn_1234567890abcdef1234567890abcdef",
        cf_client_id="cid.access",
        cf_client_secret="cfast_secret_value_12345678901234567890",
    )
    seen_reqs: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    pages = [
        {"success": True, "scheduleTask": [{"taskId": "t1", "title": "A"}], "nextPageToken": "p2"},
        {"success": True, "scheduleTask": [{"taskId": "t2", "title": "B", "isDeleted": "Y"}, {"taskId": "t3", "title": "C"}]},
    ]

    def fake_open(req, timeout=15.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        seen_reqs.append((req.full_url, dict(req.header_items()), body))
        return _FakeHttpResponse(pages.pop(0))

    with mock.patch.object(client._opener, "open", side_effect=fake_open):
        tasks = client.list_tasks()

    assert [t["taskId"] for t in tasks] == ["t1", "t3"]
    assert seen_reqs[0][2] == {}
    assert seen_reqs[1][2] == {"nextPageTokens": "p2"}
    headers = {k.lower(): v for k, v in seen_reqs[0][1].items()}
    assert headers["authorization"] == "Bearer sn_1234567890abcdef1234567890abcdef"
    assert headers["cf-access-client-id"] == "cid.access"
    assert headers["cf-access-client-secret"] == "cfast_secret_value_12345678901234567890"


def test_client_refuses_redirects_and_errors_fail_closed():
    client = SupernoteClient(
        "https://supernote.poirierlavoie.ca",
        "sn_1234567890abcdef1234567890abcdef",
    )
    from utils.supernote_client import _NoRedirectHandler

    no_redir = next(h for h in client._opener.handlers if isinstance(h, _NoRedirectHandler))
    with pytest.raises(SupernoteApiError) as exc_info:
        no_redir.redirect_request(None, None, 302, "Found", {}, "https://evil.example/login")
    assert exc_info.value.reason == "redirect_refused"
    assert exc_info.value.status_code == 302

    err_500 = urllib.error.HTTPError(
        "https://supernote.poirierlavoie.ca/api/file/schedule/task/all",
        500,
        "Internal Server Error",
        hdrs={},
        fp=io.BytesIO(b"secret server body"),
    )
    with mock.patch.object(client._opener, "open", side_effect=err_500):
        with pytest.raises(SupernoteApiError) as exc500:
            client.list_tasks()
    assert exc500.value.status_code == 500
    assert "secret server body" not in str(exc500.value)

    with mock.patch.object(
        client._opener,
        "open",
        return_value=_FakeHttpResponse({"success": False, "errorCode": "E999"}),
    ):
        with pytest.raises(SupernoteApiError) as exc_refused:
            client.list_tasks()
    assert exc_refused.value.reason == "E999"


def test_client_update_task_clears_timestamps_with_zero_and_omits_links():
    client = SupernoteClient(
        "https://supernote.poirierlavoie.ca",
        "sn_1234567890abcdef1234567890abcdef",
    )
    captured: list[dict[str, Any]] = []

    def fake_open(req, timeout=15.0):
        captured.append(json.loads(req.data.decode("utf-8")))
        return _FakeHttpResponse({"success": True, "taskId": "sn-1"})

    with mock.patch.object(client._opener, "open", side_effect=fake_open):
        client.update_task(
            "sn-1",
            title="Relire mémoire",
            task_list_id="grp-1",
            detail="",
            status="needsAction",
            importance=None,
            due_time=0,
            completed_time=0,
            last_modified=123456789,
        )

    payload = captured[0]
    assert payload["dueTime"] == 0
    assert payload["completedTime"] == 0
    assert "importance" in payload and payload["importance"] is None
    assert "links" not in payload
    assert decode_task_link_path(_encode_link("/Note/Athéna/2026-014/A.note")) == "/Note/Athéna/2026-014/A.note"
    assert decode_task_link_path("not-valid-b64!!!") == ""


def test_client_update_and_delete_group():
    client = SupernoteClient(
        "https://supernote.poirierlavoie.ca",
        "sn_1234567890abcdef1234567890abcdef",
    )
    seen: list[tuple[str, str, Optional[dict[str, Any]]]] = []

    def fake_open(req, timeout=15.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.get_method(), req.full_url, body))
        return _FakeHttpResponse({"success": True})

    with mock.patch.object(client._opener, "open", side_effect=fake_open):
        client.update_group("grp-1", "2026-014 — Nouveau nom")
        assert client.delete_group("grp-1") is True

    assert seen[0][0] == "PUT"
    assert seen[0][1].endswith("/api/file/schedule/group")
    assert seen[0][2]["taskListId"] == "grp-1"
    assert seen[0][2]["title"] == "2026-014 — Nouveau nom"
    assert seen[1][0] == "DELETE"
    assert seen[1][1].endswith("/api/file/schedule/group/grp-1")

    err_404 = urllib.error.HTTPError(
        "https://supernote.poirierlavoie.ca/api/file/schedule/group/grp-missing",
        404,
        "Not Found",
        hdrs={},
        fp=io.BytesIO(b""),
    )
    with mock.patch.object(client._opener, "open", side_effect=err_404):
        assert client.delete_group("grp-missing") is False


# ── 2. Cron route guard & provenance tests ──────────────────────────────


def test_cron_route_guards_and_stamps_cron_provenance(fake_db, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(taches_supernote_bp)
    client_http = app.test_client()

    assert client_http.get("/taches/supernote/sync").status_code == 403

    monkeypatch.setattr(Config, "MIROIR_SUPERNOTE_ACTIF", False)
    resp = client_http.get("/taches/supernote/sync", headers={"X-Appengine-Cron": "true"})
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": False}

    monkeypatch.setattr(Config, "MIROIR_SUPERNOTE_ACTIF", True)
    monkeypatch.setattr(Config, "SUPERNOTE_URL", "")
    resp = client_http.get("/taches/supernote/sync", headers={"X-Appengine-Cron": "true"})
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": True, "configured": False}

    sn = FakeSupernoteClient()
    gid = sn.create_group(miroir_supernote.GENERAL_GROUP_TITLE)
    sn.tasks["sn-in-1"] = {
        "taskId": "sn-in-1",
        "taskListId": gid,
        "title": "Préparer cahier d'autorités",
        "detail": "",
        "status": "needsAction",
        "importance": None,
        "dueTime": 0,
        "completedTime": 0,
        "links": None,
        "lastModified": 5000,
    }
    monkeypatch.setattr(Config, "SUPERNOTE_URL", "https://supernote.poirierlavoie.ca")
    monkeypatch.setattr(Config, "SUPERNOTE_API_KEY", "sn_1234567890abcdef1234567890abcdef")
    monkeypatch.setattr(Config, "SUPERNOTE_CF_ACCESS_CLIENT_ID", "cid.access")
    monkeypatch.setattr(Config, "SUPERNOTE_CF_ACCESS_SECRET", "cfast_" + "a" * 40)
    monkeypatch.setattr(miroir_supernote, "_build_default_client", lambda: sn)

    resp = client_http.get("/taches/supernote/sync", headers={"X-Appengine-Cron": "true"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["actif"] is True and data["created_local"] == 1
    tasks = task_model.list_tasks_without_dossier_strict()
    assert len(tasks) == 1
    assert tasks[0]["created_via"] == "cron"
    assert tasks[0]["updated_via"] == "cron"


# ── 3. Per-dossier lists, open-only push & Montréal civil-day due dates ─


def test_outbound_push_per_dossier_lists_open_only_and_roundtrips_due_dates(fake_db):
    sn = FakeSupernoteClient()
    d_act = _create_dossier("2026-014", client_name="Tremblay Inc.", status="actif")
    d_att = _create_dossier("2026-015", client_name="Gagnon Ltée", status="en_attente")
    d_closed = _create_dossier("2025-001", client_name="Archive Inc.", status="fermé")

    t_act, _ = task_model.create_task({
        "title": "Déposer demande",
        "dossier_id": d_act["id"],
        "dossier_number": "2026-014",
        "priority": "haute",
        "status": "en_cours",
        "due_date": datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc),
    })
    task_model.create_task({
        "title": "Attendre réponse",
        "dossier_id": d_att["id"],
        "dossier_number": "2026-015",
    })
    task_model.create_task({"title": "Appeler syndic"})
    task_model.create_task({
        "title": "Archive fermée",
        "dossier_id": d_closed["id"],
        "dossier_number": "2025-001",
    })
    task_model.create_task({
        "title": "Tâche déjà terminée",
        "dossier_id": d_act["id"],
        "dossier_number": "2026-014",
        "status": "terminée",
    })
    task_model.create_task({"title": "Tâche annulée", "status": "annulée"})

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["created_remote"] == 3
    assert res["groups_created"] == 3
    assert sorted(g["title"] for g in sn.groups.values()) == [
        "2026-014 — Tremblay Inc.",
        "2026-015 — Gagnon Ltée",
        "Athéna — Général",
    ]

    # Tasks sit in their own lists with clean unprefixed titles.
    gid_14 = _group_id_by_title(sn, "2026-014 — Tremblay Inc.")
    gid_15 = _group_id_by_title(sn, "2026-015 — Gagnon Ltée")
    gid_gen = _group_id_by_title(sn, "Athéna — Général")
    by_title = {t["title"]: t for t in sn.tasks.values()}
    assert sorted(by_title) == ["Appeler syndic", "Attendre réponse", "Déposer demande"]
    assert by_title["Déposer demande"]["taskListId"] == gid_14
    assert by_title["Attendre réponse"]["taskListId"] == gid_15
    assert by_title["Appeler syndic"]["taskListId"] == gid_gen

    # Verify Montréal noon encoding (never shifts to 2026-12-30 in America/Toronto).
    sn_act = by_title["Déposer demande"]
    assert sn_act["importance"] == "high"
    decoded_mtl = datetime.fromtimestamp(sn_act["dueTime"] / 1000.0, tz=MTL)
    assert decoded_mtl.date() == date(2026, 12, 31)
    assert decoded_mtl.hour == 12

    # Same-day Manta time change -> zero ping-pong, keeps en_cours and etag.
    sn_act["dueTime"] = int(datetime(2026, 12, 31, 10, 22, 47, tzinfo=MTL).timestamp() * 1000)
    sn_act["lastModified"] += 5000
    before_etag = task_model.get_task_strict(t_act["id"])["etag"]

    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["updated_local"] == 0
    assert res2["updated_remote"] == 0
    assert res2["groups_created"] == 0
    reloaded = task_model.get_task_strict(t_act["id"])
    assert reloaded["status"] == "en_cours"
    assert reloaded["etag"] == before_etag

    # Different-day Manta edit -> updates Athena civil date without altering dossier_id.
    sn_act["dueTime"] = int(datetime(2027, 1, 5, 10, 22, tzinfo=MTL).timestamp() * 1000)
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["updated_local"] == 1
    assert res3["updated_remote"] == 0
    reloaded2 = task_model.get_task_strict(t_act["id"])
    assert reloaded2["due_date"] == datetime(2027, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert reloaded2["dossier_id"] == d_act["id"]
    assert reloaded2["status"] == "en_cours"

    # Renaming the dossier client renames its Supernote list in place without recreating.
    dossier_model.update_dossier(
        d_act["id"],
        {"clients": [{"id": "p-1", "name": "Tremblay & Associés"}]},
    )
    res4 = miroir_supernote.executer_synchro(client=sn)
    assert res4["groups_created"] == 0
    assert sn.update_group_calls == 1
    assert sn.groups[gid_14]["title"] == "2026-014 — Tremblay & Associés"


# ── 4. Completions, protocol cascade, drain, list moves & deletion ──────


def test_inbound_completion_cascades_protocol_and_drains_and_refuses_protocol_move(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-020", client_name="Bouchard Inc.", status="actif")
    _create_dossier("2026-022", client_name="Roy Ltée", status="actif")
    proto, errs = protocol_model.create_protocol(
        d["id"],
        "cs_ordinaire",
        datetime(2026, 1, 10, tzinfo=timezone.utc),
        {},
        auto_create_tasks=True,
    )
    assert not errs and proto is not None
    step = next(s for s in proto["steps"] if s.get("linked_task_id"))
    step_id = step["id"]
    linked_task_id = step["linked_task_id"]

    miroir_supernote.executer_synchro(client=sn)
    link_doc = fake_db.collection(miroir_supernote.COLLECTION).document(f"task:{linked_task_id}").get().to_dict()
    sn_id = link_doc["supernote_task_id"]
    gid_20 = _group_id_by_title(sn, "2026-020 — Bouchard Inc.")
    gid_22 = _group_id_by_title(sn, "2026-022 — Roy Ltée")
    assert sn.tasks[sn_id]["taskListId"] == gid_20

    # Moving a protocol-linked task to another dossier list on Manta is refused
    # fail-closed by models/task.py and restored to its protocol list on Pass 2.
    sn.tasks[sn_id]["taskListId"] = gid_22
    res_move = miroir_supernote.executer_synchro(client=sn)
    assert res_move["updated_local"] == 0
    assert res_move["updated_remote"] == 1
    assert task_model.get_task_strict(linked_task_id)["dossier_id"] == d["id"]
    assert sn.tasks[sn_id]["taskListId"] == gid_20

    # Checking off on Manta marks Athena terminée, advances protocol step, bumps DAV CTag,
    # and drains the completed task off Supernote in the same pass!
    ctag_before = dav_sync.get_ctag(dav_sync.collection_for(d["id"]))
    sn.tasks[sn_id]["status"] = "completed"
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["updated_local"] == 1
    assert res["drained_remote"] == 1
    assert sn_id not in sn.tasks
    assert task_model.get_task_strict(linked_task_id)["status"] == "terminée"
    assert dav_sync.get_ctag(dav_sync.collection_for(d["id"])) != ctag_before
    step_after = (
        fake_db.collection("protocols")
        .document(proto["id"])
        .collection("steps")
        .document(step_id)
        .get()
        .to_dict()
    )
    assert step_after["status"] == "complété"


def test_manta_list_move_reassigns_dossier_and_relocates_dav_ctags(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-025", client_name="Lavoie Inc.", status="actif")
    t, _ = task_model.create_task({"title": "Appeler expert"})
    miroir_supernote.executer_synchro(client=sn)
    sn_id = next(iter(sn.tasks))
    gid_gen = _group_id_by_title(sn, "Athéna — Général")
    gid_25 = _group_id_by_title(sn, "2026-025 — Lavoie Inc.")
    assert sn.tasks[sn_id]["taskListId"] == gid_gen

    ctag_gen_before = dav_sync.get_ctag(dav_sync.collection_for(None))
    ctag_dos_before = dav_sync.get_ctag(dav_sync.collection_for(d["id"]))

    # Move task from Général into 2026-025 on Manta
    sn.tasks[sn_id]["taskListId"] = gid_25
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["updated_local"] == 1
    assert res["updated_remote"] == 0
    reloaded = task_model.get_task_strict(t["id"])
    assert reloaded["dossier_id"] == d["id"]
    assert reloaded["dossier_number"] == "2026-025"
    assert reloaded["title"] == "Appeler expert"
    assert dav_sync.get_ctag(dav_sync.collection_for(None)) != ctag_gen_before
    assert dav_sync.get_ctag(dav_sync.collection_for(d["id"])) != ctag_dos_before

    # Move back to Général
    sn.tasks[sn_id]["taskListId"] = gid_gen
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["updated_local"] == 1
    assert task_model.get_task_strict(t["id"])["dossier_id"] is None


def test_manta_deletion_marks_athena_task_annulee_and_bumps_ctag(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-021", status="actif")
    t, _ = task_model.create_task({
        "title": "Vérifier bordereau",
        "dossier_id": d["id"],
        "dossier_number": "2026-021",
    })
    miroir_supernote.executer_synchro(client=sn)
    sn_id = next(iter(sn.tasks))
    ctag_before = dav_sync.get_ctag(dav_sync.collection_for(d["id"]))

    del sn.tasks[sn_id]
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["cancelled_local"] == 1
    reloaded = task_model.get_task_strict(t["id"])
    assert reloaded is not None
    assert reloaded["status"] == "annulée"
    assert dav_sync.get_ctag(dav_sync.collection_for(d["id"])) != ctag_before
    assert not fake_db.collection(miroir_supernote.COLLECTION).document(f"task:{t['id']}").get().exists


# ── 5. Inbound new-task pickup rules (per-dossier lists + Inbox + Lasso) ─


def test_inbound_pickup_rules_and_personal_inbox_privacy(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-014", client_name="Tremblay Inc.", status="actif")
    # Bootstrap managed lists first
    miroir_supernote.executer_synchro(client=sn)
    gid_gen = _group_id_by_title(sn, "Athéna — Général")
    gid_14 = _group_id_by_title(sn, "2026-014 — Tremblay Inc.")

    lasso_link = _encode_link("/Note/Athéna/2026-014/Audience.note", page=2)
    sn.tasks["sn-1"] = {
        "taskId": "sn-1",
        "taskListId": gid_gen,
        "title": "Relancer assureur",
        "detail": "",
        "status": "needsAction",
        "importance": None,
        "dueTime": 0,
        "completedTime": 0,
        "links": None,
        "lastModified": 100,
    }
    sn.tasks["sn-2"] = {
        "taskId": "sn-2",
        "taskListId": gid_14,  # Unprefixed directly inside dossier list!
        "title": "Vérifier signification",
        "detail": "Huissier",
        "status": "needsAction",
        "importance": "high",
        "dueTime": 0,
        "completedTime": 0,
        "links": None,
        "lastModified": 101,
    }
    sn.tasks["sn-3"] = {
        "taskId": "sn-3",
        "taskListId": None,  # Default Inbox, prefixed
        "title": "2026-014 Préparer interrogatoire",
        "detail": "",
        "status": "needsAction",
        "importance": None,
        "dueTime": 0,
        "completedTime": 0,
        "links": None,
        "lastModified": 102,
    }
    sn.tasks["sn-4"] = {
        "taskId": "sn-4",
        "taskListId": None,  # Default Inbox, lassoed from /Note/Athéna/2026-014/...
        "title": "Demander pièces manquantes",
        "detail": "",
        "status": "needsAction",
        "importance": None,
        "dueTime": 0,
        "completedTime": 0,
        "links": lasso_link,
        "lastModified": 103,
    }
    sn.tasks["sn-personal"] = {
        "taskId": "sn-personal",
        "taskListId": None,  # Plain personal Inbox task -> must stay untouched!
        "title": "Acheter du lait",
        "detail": "Épicerie",
        "status": "needsAction",
        "importance": None,
        "dueTime": 0,
        "completedTime": 0,
        "links": None,
        "lastModified": 104,
    }

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["created_local"] == 4

    gen_tasks = task_model.list_tasks_without_dossier_strict()
    assert [t["title"] for t in gen_tasks] == ["Relancer assureur"]

    dos_tasks = sorted(task_model.list_tasks_strict(d["id"]), key=lambda x: x["title"])
    assert [t["title"] for t in dos_tasks] == [
        "Demander pièces manquantes",
        "Préparer interrogatoire",
        "Vérifier signification",
    ]
    verif = next(t for t in dos_tasks if t["title"] == "Vérifier signification")
    assert verif["priority"] == "haute"
    assert verif["description"] == "Huissier"

    # Both Inbox-captured tasks were moved to 2026-014's list with clean titles,
    # and the lassoed task preserved its handwriting deep-link!
    assert sn.tasks["sn-3"]["taskListId"] == gid_14
    assert sn.tasks["sn-3"]["title"] == "Préparer interrogatoire"
    assert sn.tasks["sn-4"]["taskListId"] == gid_14
    assert sn.tasks["sn-4"]["title"] == "Demander pièces manquantes"
    assert sn.tasks["sn-4"]["links"] == lasso_link

    # Personal Inbox task was never imported and never touched on Manta!
    assert sn.tasks["sn-personal"]["taskListId"] is None
    assert sn.tasks["sn-personal"]["title"] == "Acheter du lait"


# ── 6. Legacy single-list migration, closure cleanup, conflicts & errors ─


def test_legacy_single_group_migration_moves_open_drains_done_and_deletes_old_group(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-014", client_name="Tremblay Inc.", status="actif")
    t_open_dos, _ = task_model.create_task({
        "title": "Déposer demande",
        "dossier_id": d["id"],
        "dossier_number": "2026-014",
    })
    t_open_gen, _ = task_model.create_task({"title": "Appeler syndic"})
    t_done_dos, _ = task_model.create_task({
        "title": "Signifier requête",
        "dossier_id": d["id"],
        "dossier_number": "2026-014",
        "status": "terminée",
    })

    # Seed exact single-list legacy state (v1 _meta and v1 task links without sn_group_id)
    legacy_gid = sn.create_group("Athéna")
    sn_dos = sn.create_task(title="[2026-014] Déposer demande", task_list_id=legacy_gid)
    sn_gen = sn.create_task(title="Appeler syndic", task_list_id=legacy_gid)
    sn_done = sn.create_task(
        title="[2026-014] Signifier requête",
        task_list_id=legacy_gid,
        status="completed",
    )
    sn_new_in_legacy = sn.create_task(title="Vérifier frais", task_list_id=legacy_gid)

    now = datetime.now(timezone.utc)
    fake_db.collection(miroir_supernote.COLLECTION).document("_meta").set({
        "athena_group_id": legacy_gid,
        "updated_at": now,
    })
    for aid, sn_id, task_doc, sn_title, sn_status in (
        (t_open_dos["id"], sn_dos, t_open_dos, "[2026-014] Déposer demande", "needsAction"),
        (t_open_gen["id"], sn_gen, t_open_gen, "Appeler syndic", "needsAction"),
        (t_done_dos["id"], sn_done, t_done_dos, "[2026-014] Signifier requête", "completed"),
    ):
        fake_db.collection(miroir_supernote.COLLECTION).document(f"task:{aid}").set({
            "athena_task_id": aid,
            "supernote_task_id": sn_id,
            "athena_etag": task_doc["etag"],
            "supernote_update_time": 1000,
            "sn_title": sn_title,
            "sn_detail": "",
            "sn_status": sn_status,
            "sn_importance": "",
            "sn_due_iso": "",
            "updated_at": now,
        })

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["errors"] == 0
    assert res["conflicts"] == 0
    assert res["updated_local"] == 0
    assert res["created_local"] == 1
    assert res["drained_remote"] == 1
    assert res["groups_deleted"] == 1

    # Legacy "Athéna" group is gone; only Général and 2026-014 remain.
    assert legacy_gid not in sn.groups
    gid_gen = _group_id_by_title(sn, "Athéna — Général")
    gid_14 = _group_id_by_title(sn, "2026-014 — Tremblay Inc.")

    # Completed task drained; all 3 open tasks preserved and relocated cleanly!
    assert sn_done not in sn.tasks
    assert task_model.get_task_strict(t_done_dos["id"])["status"] == "terminée"
    assert sn.tasks[sn_dos]["taskListId"] == gid_14
    assert sn.tasks[sn_dos]["title"] == "Déposer demande"
    assert task_model.get_task_strict(t_open_dos["id"])["dossier_id"] == d["id"]
    assert sn.tasks[sn_gen]["taskListId"] == gid_gen
    assert sn.tasks[sn_new_in_legacy]["taskListId"] == gid_gen


def test_dossier_closure_drains_and_deletes_group_and_reopen_restores(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-030", client_name="Mercier Inc.", status="actif")
    t_open, _ = task_model.create_task({
        "title": "Préparer plan",
        "dossier_id": d["id"],
        "dossier_number": "2026-030",
    })
    t_done, _ = task_model.create_task({
        "title": "Envoyer mise en demeure",
        "dossier_id": None,
        "status": "terminée",
        "completed_date": datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc),
    })

    # Completed tasks are never pushed; only the open task lands in 2026-030's list.
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["created_remote"] == 1
    assert len(sn.tasks) == 1
    gid_30 = _group_id_by_title(sn, "2026-030 — Mercier Inc.")

    # Close dossier -> open task drained AND empty dossier list deleted; Athena task stays open.
    dossier_model.update_dossier(d["id"], {"status": "fermé"})
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["drained_remote"] == 1
    assert res2["groups_deleted"] == 1
    assert gid_30 not in sn.groups
    assert len(sn.tasks) == 0
    assert task_model.get_task_strict(t_open["id"])["status"] == "à_faire"
    assert task_model.get_task_strict(t_done["id"])["status"] == "terminée"

    # Reopen dossier -> list recreated and open task restored!
    dossier_model.update_dossier(d["id"], {"status": "actif"})
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["groups_created"] == 1
    assert res3["created_remote"] == 1
    assert len(sn.tasks) == 1
    new_gid_30 = _group_id_by_title(sn, "2026-030 — Mercier Inc.")
    assert next(iter(sn.tasks.values()))["taskListId"] == new_gid_30


def test_simultaneous_conflict_preserves_manta_detail_with_athena_structure(fake_db):
    sn = FakeSupernoteClient()
    t, _ = task_model.create_task({
        "title": "Rédiger défense",
        "description": "Version web",
        "priority": "normale",
    })
    miroir_supernote.executer_synchro(client=sn)
    sn_id = next(iter(sn.tasks))

    task_model.update_task(
        t["id"],
        {"title": "Rédiger défense (final)", "priority": "haute"},
        expected_etag=t["etag"],
    )
    sn.tasks[sn_id]["title"] = "Rédiger défense (brouillon tablette)"
    sn.tasks[sn_id]["detail"] = "Penser à l'art. 1458 C.c.Q."

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["conflicts"] == 1
    assert res["updated_remote"] == 1

    reloaded = task_model.get_task_strict(t["id"])
    assert reloaded["title"] == "Rédiger défense (final)"
    assert reloaded["priority"] == "haute"
    assert "Version web" in reloaded["description"]
    assert "Penser à l'art. 1458 C.c.Q." in reloaded["description"]
    assert sn.tasks[sn_id]["title"] == "Rédiger défense (final)"
    assert sn.tasks[sn_id]["importance"] == "high"
    assert "Penser à l'art. 1458 C.c.Q." in sn.tasks[sn_id]["detail"]


def test_fail_closed_on_supernote_or_firestore_read_error(fake_db, monkeypatch):
    sn = FakeSupernoteClient()
    t, _ = task_model.create_task({"title": "Ne jamais annuler sur panne"})
    miroir_supernote.executer_synchro(client=sn)
    assert len(sn.tasks) == 1

    with mock.patch.object(sn, "list_tasks", side_effect=SupernoteApiError("http_503", status_code=503)):
        with pytest.raises(SupernoteApiError):
            miroir_supernote.executer_synchro(client=sn)
    assert task_model.get_task_strict(t["id"])["status"] == "à_faire"
    assert sn.delete_task_calls == 0
    assert sn.delete_group_calls == 0

    monkeypatch.setattr(
        task_model,
        "list_tasks_without_dossier_strict",
        mock.Mock(side_effect=RuntimeError("firestore down")),
    )
    with pytest.raises(RuntimeError):
        miroir_supernote.executer_synchro(client=sn)
    assert sn.delete_task_calls == 0
    assert sn.delete_group_calls == 0
    assert len(sn.tasks) == 1


# ── 7. SupernoteClient VFS & OSS rebasing wire tests ────────────────────


def test_client_vfs_oss_rebasing_rejects_external_urls_and_enforces_size_cap():
    client = SupernoteClient(
        "https://supernote.poirierlavoie.ca",
        "sn_1234567890abcdef1234567890abcdef",
        cf_client_id="cid.access",
        cf_client_secret="cfast_" + "x" * 40,
    )
    # Rebase internal http:// reverse-proxy URL onto https:// base URL.
    rebased = client._rebase_oss_url(
        "http://127.0.0.1:8080/api/oss/pdf/79246?signature=tok123"
    )
    assert rebased == "https://supernote.poirierlavoie.ca/api/oss/pdf/79246?signature=tok123"

    # Reject non-/api/oss/ paths and path traversal fail-closed.
    for bad in (
        "https://evil.example/steal?x=1",
        "https://supernote.poirierlavoie.ca/api/oss/../admin/users",
        "",
    ):
        with pytest.raises(SupernoteApiError):
            client._rebase_oss_url(bad)

    # Full 3-step upload_bytes wire flow (apply -> multipart /api/oss/upload -> finish)
    seen: list[tuple[str, str]] = []

    def fake_open(req, timeout=15.0):
        seen.append((req.get_method(), req.full_url))
        if req.full_url.endswith("/api/file/upload/apply"):
            return _FakeHttpResponse({
                "success": True,
                "fullUploadUrl": "http://127.0.0.1:8080/api/oss/upload?path=u1.pdf&signature=s1",
                "innerName": "u1.pdf",
            })
        if "/api/oss/upload?" in req.full_url:
            assert req.full_url.startswith("https://supernote.poirierlavoie.ca/api/oss/upload?")
            assert b'name="file"' in req.data
            assert _MINIMAL_PDF in req.data
            return _FakeHttpResponse({"success": True, "innerName": "u1.pdf", "md5": "abc"})
        if req.full_url.endswith("/api/file/upload/finish"):
            body = json.loads(req.data.decode("utf-8"))
            assert body["innerName"] == "u1.pdf"
            assert body["fileSize"] == len(_MINIMAL_PDF)
            return _FakeHttpResponse({"success": True})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    with mock.patch.object(client._opener, "open", side_effect=fake_open):
        md5_hex = client.upload_bytes(200, "00 - Aperçu.pdf", _MINIMAL_PDF)

    assert md5_hex == hashlib.md5(_MINIMAL_PDF, usedforsecurity=False).hexdigest()
    assert len(seen) == 3

    # Oversized OSS download fails closed with blob_too_large.
    class _BigStream:
        def __init__(self) -> None:
            self._left = 3

        def read(self, _n: int = 65536) -> bytes:
            if self._left <= 0:
                return b""
            self._left -= 1
            return b"x" * 1024

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    with mock.patch.object(client._opener, "open", return_value=_BigStream()):
        with pytest.raises(SupernoteApiError) as exc_big:
            client._request_signed_bytes(
                "http://127.0.0.1:8080/api/oss/pdf/1?signature=s",
                max_bytes=1500,
            )
    assert exc_big.value.reason == "blob_too_large"


# ── 8. Handwritten notes ingestion (debounce, OCR, auto-title, PDF, PC edits)


def test_handwritten_note_debounce_ocr_status_auto_title_and_linked_pdf(fake_db, fake_bucket):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-014", client_name="Tremblay Inc.", status="actif")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    # 1) Notebook edited 2 minutes ago -> deferred by 10-minute quiet window!
    fid = sn.add_vfs_file(
        ["Note", "Athéna", "2026-014"],
        "20261227_140500.note",
        data=b"strokes-v1",
        update_time_ms=now_ms - 2 * 60 * 1000,
        create_time_ms=now_ms - 2 * 60 * 1000,
    )
    sn.note_statuses[str(fid)] = "PROCESSING"
    sn.note_transcripts[str(fid)] = {
        "pages": [{"pageIndex": 0, "pageId": "pg-1", "text": "Appel client sur offre de règlement."}],
        "titles": {"bm1": "Appel client — Offre de règlement"},
    }
    sn.note_metadata[str(fid)] = {
        "titles": [{"pageIndex": 0, "level": 1, "rect": [0, 10, 100, 30], "bitmapMd5": "bm1"}],
    }

    res1 = miroir_supernote.executer_synchro(client=sn)
    assert res1["notes_deferred"] == 1
    assert res1["notes_imported"] == 0
    assert note_model.list_notes_strict(d["id"], include_analyse=False) == []

    # 2) Notebook is now quiet (15 min old), but OCR is still PROCESSING -> still deferred!
    sn.vfs[fid]["updateTime"] = now_ms - 15 * 60 * 1000
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["notes_deferred"] == 1
    assert res2["notes_imported"] == 0

    # 3) OCR COMPLETED -> ingested with Lasso Heading auto-title + linked handwritten PDF!
    sn.note_statuses[str(fid)] = "COMPLETED"
    ctag_before = dav_sync.get_ctag(dav_sync.collection_for(d["id"]))
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["notes_imported"] == 1
    assert res3["errors"] == 0
    assert dav_sync.get_ctag(dav_sync.collection_for(d["id"])) != ctag_before

    notes = note_model.list_notes_strict(d["id"], include_analyse=False)
    assert len(notes) == 1
    imported = notes[0]
    assert imported["title"] == "Appel client — Offre de règlement"
    assert "Appel client sur offre de règlement." in imported["content"]
    assert "/documents/" in imported["content"]

    # Linked handwritten PDF stored under Travaux / Notes manuscrites with category_source == "mcp"
    docs = document_model.list_documents(dossier_id=d["id"])
    assert len(docs) == 1
    pdf_doc = docs[0]
    assert pdf_doc["category_source"] == "mcp"
    assert pdf_doc["storage_path"] in fake_bucket.blobs
    assert f"/documents/{pdf_doc['id']}" in imported["content"]
    folders = folder_model._all_folders(d["id"])
    manuscrits_folder = next(f for f in folders if f["name"] == "Notes manuscrites")
    assert pdf_doc["folder_id"] == manuscrits_folder["id"]

    # Second idle run -> zero re-imports, zero PDF re-exports.
    exports_before = sn.export_note_pdf_calls
    res4 = miroir_supernote.executer_synchro(client=sn)
    assert res4["notes_imported"] == 0
    assert res4["notes_updated"] == 0
    assert sn.export_note_pdf_calls == exports_before


def test_handwritten_note_pc_edit_protection_appends_only_new_pages_and_replaces_pdf(fake_db, fake_bucket):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-014", client_name="Tremblay Inc.", status="actif")
    old_ms = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000)

    fid = sn.add_vfs_file(
        ["Note", "Athéna", "2026-014"],
        "20261227_090000.note",
        data=b"strokes-p1",
        update_time_ms=old_ms,
        create_time_ms=old_ms,
    )
    sn.note_statuses[str(fid)] = "COMPLETED"
    sn.note_transcripts[str(fid)] = {
        "pages": [{"pageIndex": 0, "pageId": "pg-1", "text": "Audience matinale — témoin 1."}],
        "titles": {},
    }

    miroir_supernote.executer_synchro(client=sn)
    note = note_model.list_notes_strict(d["id"], include_analyse=False)[0]
    old_pdf = document_model.list_documents(dossier_id=d["id"])[0]
    old_pdf_id = old_pdf["id"]

    # Lawyer polishes title & body on PC web UI.
    polished, errs = note_model.update_note(
        note["id"],
        {
            "title": "Audience — Témoignage du président (révisé)",
            "content": f"*[Voir l'original manuscrit (PDF)](/documents/{old_pdf_id})*\n\nVersion polie sur PC.",
        },
        expected_etag=note["etag"],
    )
    assert not errs and polished is not None

    # Later on Manta, lawyer reopens same .note and adds Page 2!
    sn.vfs[fid]["md5"] = hashlib.md5(b"strokes-p1-p2", usedforsecurity=False).hexdigest()
    sn.note_transcripts[str(fid)] = {
        "pages": [
            {"pageIndex": 0, "pageId": "pg-1", "text": "Audience matinale — témoin 1."},
            {"pageIndex": 1, "pageId": "pg-2", "text": "Contre-interrogatoire — aveu sur le délai."},
        ],
        "titles": {},
    }

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["notes_updated"] == 1
    assert res["errors"] == 0

    reloaded = note_model.get_note_strict(note["id"])
    # PC title and PC text are preserved; only Page 2 appended under divider!
    assert reloaded["title"] == "Audience — Témoignage du président (révisé)"
    assert "Version polie sur PC." in reloaded["content"]
    assert "Contre-interrogatoire — aveu sur le délai." in reloaded["content"]
    assert "Audience matinale — témoin 1." not in reloaded["content"]

    # Superseded handwritten PDF replaced cleanly and link refreshed!
    docs_after = document_model.list_documents(dossier_id=d["id"])
    assert len(docs_after) == 1
    new_pdf_id = docs_after[0]["id"]
    assert new_pdf_id != old_pdf_id
    assert f"/documents/{new_pdf_id}" in reloaded["content"]
    assert old_pdf_id not in reloaded["content"]

    # Revision snapshot archived atomically in notes/{id}/revisions/
    revs = list(
        fake_db.collection("notes").document(note["id"]).collection("revisions").stream()
    )
    assert len(revs) >= 2


def test_handwritten_note_zero_keyboard_dossier_matching_and_txt_ingestion(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-018", client_name="Bélanger Inc.", status="actif")
    old_ms = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000)

    # 1) Quick note dropped at /Note/Athéna/ root with handwritten "2026-018" on first line
    f1 = sn.add_vfs_file(
        ["Note", "Athéna"],
        "20261227_100000.note",
        data=b"quick-note",
        update_time_ms=old_ms,
    )
    sn.note_statuses[str(f1)] = "COMPLETED"
    sn.note_transcripts[str(f1)] = {
        "pages": [{"pageIndex": 0, "pageId": "p0", "text": "2026-018 Appel rapide avec le client\nDétails..."}],
        "titles": {},
    }

    # 2) Unmatched .txt export at /Note/Athéna/ root -> lands in Général with custom filename
    sn.add_vfs_file(
        ["Note", "Athéna"],
        "Idées gestion cabinet.txt",
        data="Revoir gabarits de mise en demeure.".encode("utf-8"),
        update_time_ms=old_ms,
    )

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["notes_imported"] == 2
    assert res["errors"] == 0

    dos_notes = note_model.list_notes_strict(d["id"], include_analyse=False)
    assert len(dos_notes) == 1
    assert dos_notes[0]["title"] == "Appel rapide avec le client"

    gen_notes = note_model.list_notes_without_dossier_strict(include_analyse=False)
    assert len(gen_notes) == 1
    assert gen_notes[0]["title"] == "Idées gestion cabinet"
    assert "gabarits de mise en demeure" in gen_notes[0]["content"]


# ── 9. Read-only dossier briefcase & closed-dossier archive/restore ─────


def test_dossier_briefcase_apercu_notes_25_email_cap_and_idle_zero_uploads(fake_db, fake_bucket):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-040", client_name="Pelletier Ltée", status="actif")
    task_model.create_task({
        "title": "Préparer plan d'argumentation complet sur l'injonction",
        "description": "Inclure arrêts récents de la Cour d'appel.",
        "dossier_id": d["id"],
        "dossier_number": "2026-040",
    })
    note_model.ensure_analyse_note(d["id"])
    note_model.create_note({
        "dossier_id": d["id"],
        "dossier_file_number": "2026-040",
        "title": "Rencontre préparatoire",
        "content": "Points discutés avec le client.",
    })
    # Seed 27 filed .eml emails -> only top 25 most recent must land in Courriels/
    base_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(27):
        day = base_dt + timedelta(days=i)
        eml_bytes = (
            f"From: client@example.ca\r\n"
            f"To: jason@poirierlavoie.ca\r\n"
            f"Subject: Courriel {i + 1:02d}\r\n\r\n"
            f"Message numero {i + 1:02d}.\r\n"
        ).encode("utf-8")
        doc, errs = document_model.upload_document(
            dossier_id=d["id"],
            dossier_file_number="2026-040",
            file_stream=io.BytesIO(eml_bytes),
            filename=f"courriel_{i + 1:02d}.eml",
            file_size=len(eml_bytes),
            metadata={
                "display_name": f"Courriel {i + 1:02d}",
                "category": "correspondance",
                "document_date": day.date().isoformat(),
            },
            user_id="test-owner-uid",
        )
        assert not errs and doc is not None

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["errors"] == 0
    # 1 Aperçu + 2 Notes (Théorie + Rencontre) + 25 Courriels = 28 uploads
    assert res["briefcase_uploaded"] == 28

    assert "00 - Aperçu.pdf" in sn.list_vfs_names(["Document", "Athéna", "2026-040"])
    note_files = sn.list_vfs_names(["Document", "Athéna", "2026-040", "Notes"])
    assert "00 - Théorie de la cause.pdf" in note_files
    assert any("Rencontre préparatoire" in f for f in note_files)

    email_files = sn.list_vfs_names(["Document", "Athéna", "2026-040", "Courriels"])
    assert len(email_files) == 25
    # Oldest 2 (Courriel 01, Courriel 02) were excluded; newest (Courriel 27) included!
    assert not any("Courriel 01" in f for f in email_files)
    assert not any("Courriel 02" in f for f in email_files)
    assert any("Courriel 27" in f for f in email_files)

    # Idle second sync pass -> ZERO uploads!
    uploads_before = sn.upload_bytes_calls
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["briefcase_uploaded"] == 0
    assert sn.upload_bytes_calls == uploads_before

    # Adding a 28th newer email uploads it AND prunes the 25th oldest (Courriel 03)!
    newest_eml = b"From: a@b.ca\r\nSubject: Courriel 28\r\n\r\nNouveau message.\r\n"
    doc28, errs28 = document_model.upload_document(
        dossier_id=d["id"],
        dossier_file_number="2026-040",
        file_stream=io.BytesIO(newest_eml),
        filename="courriel_28.eml",
        file_size=len(newest_eml),
        metadata={
            "display_name": "Courriel 28",
            "category": "correspondance",
            "document_date": "2026-12-20",
        },
        user_id="test-owner-uid",
    )
    assert not errs28 and doc28 is not None
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["briefcase_uploaded"] == 1
    assert res3["briefcase_deleted"] == 1
    email_files_after = sn.list_vfs_names(["Document", "Athéna", "2026-040", "Courriels"])
    assert len(email_files_after) == 25
    assert any("Courriel 28" in f for f in email_files_after)
    assert not any("Courriel 03" in f for f in email_files_after)


def test_closed_dossier_deletes_briefcase_and_archives_non_empty_note_folder_and_reopen_restores(fake_db):
    sn = FakeSupernoteClient()
    d_with_note = _create_dossier("2026-050", client_name="Simard Inc.", status="actif")
    d_empty = _create_dossier("2026-051", client_name="Fortin Inc.", status="actif")
    old_ms = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000)

    # First pass creates bare file_number folders under /Note/Athéna/ and /Document/Athéna/
    miroir_supernote.executer_synchro(client=sn)
    assert "2026-050" in sn.list_vfs_names(["Note", "Athéna"])
    assert "2026-051" in sn.list_vfs_names(["Note", "Athéna"])
    assert "2026-050" in sn.list_vfs_names(["Document", "Athéna"])
    assert "2026-051" in sn.list_vfs_names(["Document", "Athéna"])

    # Add a handwritten .note inside /Note/Athéna/2026-050/
    fid = sn.add_vfs_file(
        ["Note", "Athéna", "2026-050"],
        "Notes_audience.note",
        data=b"important-handwriting",
        update_time_ms=old_ms,
    )
    sn.note_statuses[str(fid)] = "COMPLETED"
    sn.note_transcripts[str(fid)] = {
        "pages": [{"pageIndex": 0, "pageId": "p0", "text": "Notes importantes."}],
        "titles": {},
    }
    miroir_supernote.executer_synchro(client=sn)

    # Close BOTH dossiers
    dossier_model.update_dossier(d_with_note["id"], {"status": "fermé"})
    dossier_model.update_dossier(d_empty["id"], {"status": "archivé"})

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["errors"] == 0
    assert res["folders_archived"] == 1
    assert res["briefcase_deleted"] == 2

    # Both briefcases deleted from /Document/Athéna/
    assert sn.find_vfs_dir(["Document", "Athéna", "2026-050"]) is None
    assert sn.find_vfs_dir(["Document", "Athéna", "2026-051"]) is None
    # Empty /Note/Athéna/2026-051 deleted
    assert sn.find_vfs_dir(["Note", "Athéna", "2026-051"]) is None
    # Non-empty /Note/Athéna/2026-050 moved intact to /Note/Athéna/_Archives/2026-050/
    assert sn.find_vfs_dir(["Note", "Athéna", "2026-050"]) is None
    assert "Notes_audience.note" in sn.list_vfs_names(["Note", "Athéna", "_Archives", "2026-050"])

    # Reopen 2026-050 -> archived folder moves back to /Note/Athéna/2026-050/ and briefcase restores!
    dossier_model.update_dossier(d_with_note["id"], {"status": "actif"})
    res_reopen = miroir_supernote.executer_synchro(client=sn)
    assert res_reopen["errors"] == 0
    assert "Notes_audience.note" in sn.list_vfs_names(["Note", "Athéna", "2026-050"])
    assert sn.find_vfs_dir(["Note", "Athéna", "_Archives", "2026-050"]) is None
    assert "00 - Aperçu.pdf" in sn.list_vfs_names(["Document", "Athéna", "2026-050"])


def test_fail_closed_vfs_read_error_protects_briefcase_and_archives(fake_db):
    sn = FakeSupernoteClient()
    _create_dossier("2026-060", client_name="Côté Inc.", status="actif")
    miroir_supernote.executer_synchro(client=sn)
    deletes_before = sn.delete_items_calls
    moves_before = sn.move_items_calls

    with mock.patch.object(
        sn, "list_directory", side_effect=SupernoteApiError("http_503", status_code=503)
    ):
        with pytest.raises(SupernoteApiError):
            miroir_supernote.executer_synchro(client=sn)

    assert sn.delete_items_calls == deletes_before
    assert sn.move_items_calls == moves_before


def test_general_notes_pushed_to_document_general_and_ingested_from_note_general(fake_db, fake_bucket):
    sn = FakeSupernoteClient()
    old_ms = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000)

    # 1) Create a General note in Athena (typed on PC)
    n_pc, errs = note_model.create_note({
        "title": "Plan hebdomadaire du cabinet",
        "content": "Priorités de la semaine.",
        "dossier_id": "",
    })
    assert not errs and n_pc is not None

    # 2) Place handwritten notes in /Note/Athéna/Général/ and a worksheet subfolder
    fid_root = sn.add_vfs_file(
        ["Note", "Athéna", "Général"],
        "20261228_080000.note",
        data=b"daily-strokes",
        update_time_ms=old_ms,
    )
    sn.note_statuses[str(fid_root)] = "COMPLETED"
    sn.note_transcripts[str(fid_root)] = {
        "pages": [{"pageIndex": 0, "pageId": "p0", "text": "Feuille quotidienne — lundi"}],
        "titles": {},
    }
    sn.add_vfs_file(
        ["Note", "Athéna", "Général", "Hebdomadaire"],
        "Semaine 52.txt",
        data="Revue des échéances de la semaine 52.".encode("utf-8"),
        update_time_ms=old_ms,
    )

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["errors"] == 0
    assert res["notes_imported"] == 2
    # All 3 General notes (1 PC + 2 imported) pushed as PDFs into /Document/Athéna/Général/
    assert res["briefcase_uploaded"] == 3
    assert res["rapports_uploaded"] == 4
    assert "Général" in sn.list_vfs_names(["Note", "Athéna"])
    assert "Général" in sn.list_vfs_names(["Document", "Athéna"])
    gen_items = sn.list_vfs_names(["Document", "Athéna", "Général"])
    assert "Rapports" in gen_items
    gen_pdfs = [f for f in gen_items if f.endswith(".pdf")]
    assert len(gen_pdfs) == 3
    assert any("Plan hebdomadaire du cabinet" in f for f in gen_pdfs)
    assert any("Feuille quotidienne — lundi" in f for f in gen_pdfs)
    assert any("Semaine 52" in f for f in gen_pdfs)

    # Général handwritten .note also stored its visual PDF at /notes/{id}/manuscrit!
    gen_notes = note_model.list_notes_without_dossier_strict(include_analyse=False)
    hw_gen = next(n for n in gen_notes if "Feuille quotidienne" in n["title"])
    assert f"/notes/{hw_gen['id']}/manuscrit" in hw_gen["content"]
    assert f"users/test-owner-uid/notes_manuscrites/{hw_gen['id']}.pdf" in fake_bucket.blobs

    # Idle second pass -> 0 uploads
    uploads_before = sn.upload_bytes_calls
    res_idle = miroir_supernote.executer_synchro(client=sn)
    assert res_idle["briefcase_uploaded"] == 0
    assert res_idle["rapports_uploaded"] == 0
    assert sn.upload_bytes_calls == uploads_before

    # Deleting the PC General note prunes its PDF from /Document/Athéna/Général/
    ok, del_err = note_model.delete_note(n_pc["id"])
    assert ok and not del_err
    res_del = miroir_supernote.executer_synchro(client=sn)
    assert res_del["briefcase_deleted"] == 1
    gen_pdfs_after = [f for f in sn.list_vfs_names(["Document", "Athéna", "Général"]) if f.endswith(".pdf")]
    assert len(gen_pdfs_after) == 2
    assert not any("Plan hebdomadaire du cabinet" in f for f in gen_pdfs_after)


def test_briefcase_render_version_bump_rerenders_notes_and_apercu_without_reuploading_emails(
    fake_db, fake_bucket
):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-070", client_name="Lavoie Ltée", status="actif")
    n_dos, _ = note_model.create_note({
        "dossier_id": d["id"],
        "dossier_file_number": "2026-070",
        "title": "Note stratégique",
        "content": "**Point clé** : voir [CanLII](https://www.canlii.org).",
    })
    n_gen, _ = note_model.create_note({
        "dossier_id": "",
        "title": "Plan cabinet",
        "content": "- ☐ Priorité 1",
    })
    eml_bytes = b"From: client@example.ca\r\nSubject: Suivi\r\n\r\nBonjour.\r\n"
    doc_eml, errs = document_model.upload_document(
        dossier_id=d["id"],
        dossier_file_number="2026-070",
        file_stream=io.BytesIO(eml_bytes),
        filename="suivi.eml",
        file_size=len(eml_bytes),
        metadata={
            "display_name": "Suivi",
            "category": "correspondance",
            "document_date": "2026-12-15",
        },
        user_id="test-owner-uid",
    )
    assert not errs and doc_eml is not None

    # Initial sync establishes current remote files and bookkeeping docs.
    res1 = miroir_supernote.executer_synchro(client=sn)
    assert res1["errors"] == 0
    assert res1["briefcase_uploaded"] == 4  # 1 Aperçu + 1 dossier note + 1 email + 1 general note

    # Downgrade stored hashes in Firestore to simulate legacy v1 state (unchanged email hash).
    brief_dos_ref = fake_db.collection(miroir_supernote.COLLECTION).document(
        f"{miroir_supernote_fichiers.BRIEF_KEY_PREFIX}{d['id']}"
    )
    brief_dos = brief_dos_ref.get().to_dict()
    dos_note_fname = brief_dos["notes"][n_dos["id"]]["file_name"]
    brief_dos["apercu_hash"] = "legacy-v1-apercu-hash"
    brief_dos["notes"][n_dos["id"]]["hash"] = miroir_supernote_fichiers._sha256_text(
        f"{n_dos['etag']}|{dos_note_fname}"
    )
    brief_dos_ref.set(brief_dos)

    brief_gen_ref = fake_db.collection(miroir_supernote.COLLECTION).document(
        f"{miroir_supernote_fichiers.BRIEF_KEY_PREFIX}{miroir_supernote_fichiers.GENERAL_BRIEF_KEY}"
    )
    brief_gen = brief_gen_ref.get().to_dict()
    gen_note_fname = brief_gen["notes"][n_gen["id"]]["file_name"]
    brief_gen["notes"][n_gen["id"]]["hash"] = miroir_supernote_fichiers._sha256_text(
        f"{n_gen['etag']}|{gen_note_fname}"
    )
    brief_gen_ref.set(brief_gen)

    # Next sync re-uploads Aperçu + dossier Note + Général Note (3), leaving unchanged email alone!
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["errors"] == 0
    assert res2["briefcase_uploaded"] == 3

    # Following sync idles with zero uploads.
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["errors"] == 0
    assert res3["briefcase_uploaded"] == 0


# ── 10. Firm Reports, .pdf.mark ingestion, 24h hold & /notes/<id>/manuscrit


def test_firm_reports_mark_ingestion_incremental_reocr_and_24h_hold(fake_db, fake_bucket):
    from tests.test_supernote_mark import build_synthetic_mark

    sn = FakeSupernoteClient()
    d = _create_dossier("2026-088", client_name="Bouchard Inc.", status="actif")
    note_model.ensure_analyse_note(d["id"])
    task_model.create_task({
        "title": "Préparer mémoire d'appel",
        "dossier_id": d["id"],
        "dossier_number": "2026-088",
        "due_date": datetime.now(timezone.utc) + timedelta(days=5),
    })

    # Pass 1: populates dossier briefcase AND all 4 Firm Reports under Général/Rapports/
    res1 = miroir_supernote.executer_synchro(client=sn)
    assert res1["errors"] == 0
    assert res1["rapports_uploaded"] == 4
    rapport_names = sn.list_vfs_names(["Document", "Athéna", "Général", "Rapports"])
    assert rapport_names == sorted([
        miroir_supernote_fichiers.RAPPORT_TABLEAU_BORD_FILENAME,
        miroir_supernote_fichiers.RAPPORT_REPERTOIRE_FILENAME,
        miroir_supernote_fichiers.RAPPORT_WIP_AR_FILENAME,
        miroir_supernote_fichiers.RAPPORT_ETATS_FINANCIERS_FILENAME,
    ])

    # Idle pass uploads 0 reports and 0 briefcase items.
    res_idle = miroir_supernote.executer_synchro(client=sn)
    assert res_idle["rapports_uploaded"] == 0
    assert res_idle["briefcase_uploaded"] == 0

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    total_px = 1920 * 2560
    p1_ink = [(0x62, 10_000), (0x61, 400), (0x62, total_px - 10_400)]

    # 1) Annotate 00 - Théorie de la cause.pdf (dossier) — first inside 10-min quiet window!
    mark_dossier_v1 = build_synthetic_mark({1: p1_ink})
    dos_mark_fid = sn.add_vfs_file(
        ["Document", "Athéna", "2026-088", "Notes"],
        "00 - Théorie de la cause.pdf.mark",
        data=mark_dossier_v1,
        update_time_ms=now_ms - 2 * 60 * 1000,
    )
    # 2) Annotate 03 - Travaux en cours et comptes à recevoir.pdf (Général/Rapports) — quiet (30 min ago)
    mark_report_v1 = build_synthetic_mark({1: p1_ink})
    rep_mark_fid = sn.add_vfs_file(
        ["Document", "Athéna", "Général", "Rapports"],
        f"{miroir_supernote_fichiers.RAPPORT_WIP_AR_FILENAME}.mark",
        data=mark_report_v1,
        update_time_ms=now_ms - 30 * 60 * 1000,
    )

    ocr_calls: list[tuple[int, str]] = []

    def fake_ocr(page_pdf: bytes, *, page_number: int, document_label: str = "") -> str:
        assert page_pdf.startswith(b"%PDF-")
        ocr_calls.append((page_number, document_label))
        return f"- **Élément visé :** {document_label} p.{page_number}\n  - **Annotation manuscrite :** Facturer / vérifier"

    res2 = miroir_supernote.executer_synchro(client=sn, transcribe_page_fn=fake_ocr)
    assert res2["errors"] == 0
    assert res2["notes_deferred"] == 1  # dossier mark still in quiet window
    assert res2["marks_imported"] == 1  # report mark ingested!
    assert len(ocr_calls) == 1

    # Verify Général Annotation Note + visual flattened PDF at /notes/{id}/manuscrit
    gen_notes = note_model.list_notes_without_dossier_strict(include_analyse=False)
    rep_ann = next(n for n in gen_notes if n["title"].startswith("Annotations — "))
    assert "Travaux en cours et comptes à recevoir" in rep_ann["title"]
    assert f"/notes/{rep_ann['id']}/manuscrit" in rep_ann["content"]
    assert "### Page 1" in rep_ann["content"]
    assert f"users/test-owner-uid/notes_manuscrites/{rep_ann['id']}.pdf" in fake_bucket.blobs
    # Annotation Note is NOT re-exported back into /Document/Athéna/Général/!
    assert not any("Annotations" in f for f in sn.list_vfs_names(["Document", "Athéna", "Général"]))

    # Now dossier mark becomes quiet (30 min old) -> ingested into dossier with flattened PDF in Travaux/Notes manuscrites
    sn.vfs[dos_mark_fid]["updateTime"] = now_ms - 30 * 60 * 1000
    res3 = miroir_supernote.executer_synchro(client=sn, transcribe_page_fn=fake_ocr)
    assert res3["errors"] == 0
    assert res3["marks_imported"] == 1
    dos_notes = note_model.list_notes_strict(d["id"], include_analyse=False)
    dos_ann = next(n for n in dos_notes if n["title"].startswith("Annotations — "))
    assert "/documents/" in dos_ann["content"]
    docs = document_model.list_documents(dossier_id=d["id"])
    assert len(docs) == 1
    assert docs[0]["category_source"] == "mcp"
    # Annotation Note is NOT re-exported back into /Document/Athéna/2026-088/Notes/!
    assert not any("Annotations" in f for f in sn.list_vfs_names(["Document", "Athéna", "2026-088", "Notes"]))

    # Add strokes on Page 2 of Théorie de la cause (Page 1 unchanged) -> ONLY Page 2 calls OCR!
    p2_ink = [(0x62, 20_000), (0x61, 500), (0x62, total_px - 20_500)]
    mark_dossier_v2 = build_synthetic_mark({1: p1_ink, 2: p2_ink})
    sn.vfs[dos_mark_fid]["md5"] = hashlib.md5(mark_dossier_v2, usedforsecurity=False).hexdigest()
    sn.vfs_bytes[dos_mark_fid] = mark_dossier_v2
    ocr_calls.clear()

    res4 = miroir_supernote.executer_synchro(client=sn, transcribe_page_fn=fake_ocr)
    assert res4["errors"] == 0
    assert res4["marks_updated"] == 1
    # Page 1 reused from cache; only Page 2 transcribed!
    assert [p for p, _ in ocr_calls] == [2]
    reloaded_dos_ann = note_model.get_note_strict(dos_ann["id"])
    assert "### Page 1" in reloaded_dos_ann["content"]
    assert "### Page 2" in reloaded_dos_ann["content"]

    # 24-hour protection: editing Théorie de la cause while .mark is < 24h old must NOT overwrite PDF or delete .mark!
    analyse_note = note_model.find_analyse_note_strict(d["id"])
    note_model.update_note(
        analyse_note["id"],
        {"content": analyse_note["content"] + "\n\nNouveau fait ajouté sur PC."},
        expected_etag=analyse_note["etag"],
    )
    res5 = miroir_supernote.executer_synchro(client=sn, transcribe_page_fn=fake_ocr)
    assert res5["errors"] == 0
    assert res5["briefcase_uploaded"] == 0
    assert dos_mark_fid in sn.vfs

    # Advance .mark updateTime beyond 24h -> Athena clears superseded .mark and uploads refreshed PDF, keeping Annotation Note intact!
    sn.vfs[dos_mark_fid]["updateTime"] = now_ms - 25 * 60 * 60 * 1000
    res6 = miroir_supernote.executer_synchro(client=sn, transcribe_page_fn=fake_ocr)
    assert res6["errors"] == 0
    assert res6["briefcase_uploaded"] == 1
    assert dos_mark_fid not in sn.vfs
    assert note_model.get_note_strict(dos_ann["id"]) is not None


def test_note_manuscrit_route_serves_signed_url_and_cleans_up_on_delete(fake_db, fake_bucket, monkeypatch):
    from routes.notes import notes_bp

    monkeypatch.setattr("auth.is_session_active", lambda: True)
    monkeypatch.setattr(storage_identity, "request_uid", lambda: "test-owner-uid")
    n, errs = note_model.create_note({
        "title": "Annotations — Travaux en cours",
        "content": "### Page 1\n\nFacturer 2026-088.",
        "dossier_id": "",
    })
    assert not errs and n is not None

    app = Flask(__name__, template_folder=os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates"))
    app.secret_key = "test-secret"
    app.config["WTF_CSRF_ENABLED"] = False
    app.register_blueprint(notes_bp)

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["email"] = "test@example.com"
            sess["authenticated"] = True
            sess["uid"] = "test-owner-uid"
            sess["mfa_verified"] = True

        # Missing blob -> closed French error code redirect
        r_missing = client.get(f"/notes/{n['id']}/manuscrit")
        assert r_missing.status_code == 302
        assert "manuscrit_erreur=introuvable" in r_missing.headers["Location"]

        # Upload attached PDF -> 302 redirect to 15-min signed inline URL
        note_model.upload_note_manuscrit_pdf(n["id"], _MINIMAL_PDF, user_id="test-owner-uid")
        with mock.patch("models.document.sign_blob_url", return_value="https://storage.googleapis.com/signed-pdf"):
            r_ok = client.get(f"/notes/{n['id']}/manuscrit")
        assert r_ok.status_code == 302
        assert r_ok.headers["Location"] == "https://storage.googleapis.com/signed-pdf"

        # Deleting the note cleans up its attached manuscript PDF blob post-commit!
        r_del = client.post(f"/notes/{n['id']}/delete", data={"expected_etag": n["etag"]})
        assert r_del.status_code == 302
        assert f"users/test-owner-uid/notes_manuscrites/{n['id']}.pdf" not in fake_bucket.blobs
