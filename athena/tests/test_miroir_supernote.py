"""End-to-end tests for the two-way Athena <-> Supernote To-Do mirror."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import urllib.error
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from flask import Flask  # noqa: E402

with mock.patch("google.cloud.firestore.Client"):
    import models as models_pkg
    import models.dossier as dossier_model
    import models.protocol as protocol_model
    import models.task as task_model
    from config import Config
    from dav import sync as dav_sync
    from routes.taches_supernote import taches_supernote_bp
    from services import miroir_supernote
    from tz import MTL
    from utils import deadlines
    from utils.supernote_client import (
        SupernoteApiError,
        SupernoteClient,
        decode_task_link_path,
    )

from tests._fake_firestore import install as install_fake_firestore  # noqa: E402


class FakeSupernoteClient:
    """In-memory Supernote Schedule API implementing v0.30.1 wire semantics."""

    def __init__(self) -> None:
        self.groups: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self.create_group_calls = 0
        self.create_task_calls = 0
        self.update_task_calls = 0
        self.delete_task_calls = 0
        self.update_payloads: list[dict[str, Any]] = []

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
def fake_db(monkeypatch):
    return install_fake_firestore(
        monkeypatch,
        models_pkg,
        dossier_model,
        task_model,
        protocol_model,
        dav_sync,
        miroir_supernote,
    )


def _create_dossier(file_number: str, *, title: str = "Dossier test", status: str = "actif") -> dict:
    doc, errs = dossier_model.create_dossier({
        "file_number": file_number,
        "title": title,
        "clients": [{"id": "p-1", "name": "Tremblay Inc."}],
        "status": status,
    })
    assert not errs and doc is not None
    return doc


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
    # _NoRedirectHandler must raise SupernoteApiError without following 302.
    handler = client._opener.handlers[-1]
    from utils.supernote_client import _NoRedirectHandler

    no_redir = next(h for h in client._opener.handlers if isinstance(h, _NoRedirectHandler))
    with pytest.raises(SupernoteApiError) as exc_info:
        no_redir.redirect_request(None, None, 302, "Found", {}, "https://evil.example/login")
    assert exc_info.value.reason == "redirect_refused"
    assert exc_info.value.status_code == 302

    # HTTP 500 -> SupernoteApiError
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

    # success: false -> SupernoteApiError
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


# ── 2. Cron route guard & provenance tests ──────────────────────────────


def test_cron_route_guards_and_stamps_cron_provenance(fake_db, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(taches_supernote_bp)
    client_http = app.test_client()

    # Missing X-Appengine-Cron -> 403
    assert client_http.get("/taches/supernote/sync").status_code == 403

    # Disabled switch -> 200 no-op
    monkeypatch.setattr(Config, "MIROIR_SUPERNOTE_ACTIF", False)
    resp = client_http.get("/taches/supernote/sync", headers={"X-Appengine-Cron": "true"})
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": False}

    # Unconfigured -> 200 configured=False
    monkeypatch.setattr(Config, "MIROIR_SUPERNOTE_ACTIF", True)
    monkeypatch.setattr(Config, "SUPERNOTE_URL", "")
    resp = client_http.get("/taches/supernote/sync", headers={"X-Appengine-Cron": "true"})
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": True, "configured": False}

    # Enabled & configured -> runs sync and stamps created_via == "cron"
    sn = FakeSupernoteClient()
    gid = sn.create_group("Athéna")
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


# ── 3. Outbound push & Montréal civil-day due-date round-trip ───────────


def test_outbound_push_prefixes_active_dossiers_and_roundtrips_due_dates(fake_db):
    sn = FakeSupernoteClient()
    d_act = _create_dossier("2026-014", status="actif")
    d_att = _create_dossier("2026-015", status="en_attente")
    d_closed = _create_dossier("2025-001", status="fermé")

    t_act, _ = task_model.create_task({
        "title": "Déposer demande",
        "dossier_id": d_act["id"],
        "dossier_number": "2026-014",
        "priority": "haute",
        "status": "en_cours",
        "due_date": datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc),
    })
    t_att, _ = task_model.create_task({
        "title": "Attendre réponse",
        "dossier_id": d_att["id"],
        "dossier_number": "2026-015",
    })
    t_gen, _ = task_model.create_task({"title": "Appeler syndic"})
    task_model.create_task({
        "title": "Archive fermée",
        "dossier_id": d_closed["id"],
        "dossier_number": "2025-001",
    })
    task_model.create_task({"title": "Tâche annulée", "status": "annulée"})

    res = miroir_supernote.executer_synchro(client=sn)
    assert res["created_remote"] == 3
    assert sn.create_group_calls == 1
    titles = sorted(t["title"] for t in sn.tasks.values())
    assert titles == [
        "Appeler syndic",
        "[2026-014] Déposer demande",
        "[2026-015] Attendre réponse",
    ]

    # Verify Montréal noon encoding (never shifts to 2026-12-30 in America/Toronto).
    sn_act = next(t for t in sn.tasks.values() if t["title"].startswith("[2026-014]"))
    assert sn_act["importance"] == "high"
    decoded_mtl = datetime.fromtimestamp(sn_act["dueTime"] / 1000.0, tz=MTL)
    assert decoded_mtl.date() == date(2026, 12, 31)
    assert decoded_mtl.hour == 12

    # Tablet modifies dueTime to 10:22:47 EST on the SAME day -> zero ping-pong!
    sn_act["dueTime"] = int(datetime(2026, 12, 31, 10, 22, 47, tzinfo=MTL).timestamp() * 1000)
    sn_act["lastModified"] += 5000
    before_etag = task_model.get_task_strict(t_act["id"])["etag"]

    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["updated_local"] == 0
    assert res2["updated_remote"] == 0
    assert sn.create_group_calls == 1
    # Still en_cours (not demoted to à_faire) and same etag.
    reloaded = task_model.get_task_strict(t_act["id"])
    assert reloaded["status"] == "en_cours"
    assert reloaded["etag"] == before_etag

    # Tablet moves due date to 2027-01-05 10:22 EST -> updates Athena to 2027-01-05 00:00 UTC.
    sn_act["dueTime"] = int(datetime(2027, 1, 5, 10, 22, tzinfo=MTL).timestamp() * 1000)
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["updated_local"] == 1
    assert res3["updated_remote"] == 0
    reloaded2 = task_model.get_task_strict(t_act["id"])
    assert reloaded2["due_date"] == datetime(2027, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert reloaded2["status"] == "en_cours"


# ── 4. Inbound completions, protocol cascade, reopen refusal & deletion ─


def test_inbound_completion_protocol_cascade_and_closed_protocol_reopen_refusal(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-020", status="actif")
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

    # Initial outbound push
    miroir_supernote.executer_synchro(client=sn)
    link_doc = fake_db.collection(miroir_supernote.COLLECTION).document(f"task:{linked_task_id}").get().to_dict()
    sn_id = link_doc["supernote_task_id"]
    ctag_before = dav_sync.get_ctag(dav_sync.collection_for(d["id"]))

    # User checks off the task on Manta -> Athena task terminée, step complété, DAV CTag bumped.
    sn.tasks[sn_id]["status"] = "completed"
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["updated_local"] == 1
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

    # Suspend the protocol -> reopening the step is now forbidden!
    fake_db.collection("protocols").document(proto["id"]).update({"status": "suspendu"})

    # User unchecks the task on Manta -> fail-closed refusal keeps Athena terminée and reverts Manta to completed!
    sn.tasks[sn_id]["status"] = "needsAction"
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["updated_local"] == 0
    assert res2["updated_remote"] == 1
    assert task_model.get_task_strict(linked_task_id)["status"] == "terminée"
    assert sn.tasks[sn_id]["status"] == "completed"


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

    # Delete on Manta
    del sn.tasks[sn_id]
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["cancelled_local"] == 1
    reloaded = task_model.get_task_strict(t["id"])
    assert reloaded is not None
    assert reloaded["status"] == "annulée"
    assert dav_sync.get_ctag(dav_sync.collection_for(d["id"])) != ctag_before
    assert not fake_db.collection(miroir_supernote.COLLECTION).document(f"task:{t['id']}").get().exists


# ── 5. Inbound new-task pickup rules (Athéna list vs Inbox + Lasso) ─────


def test_inbound_pickup_rules_and_personal_inbox_privacy(fake_db):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-014", status="actif")
    gid = sn.create_group("Athéna")

    lasso_link = _encode_link("/Note/Athéna/2026-014/Audience.note", page=2)
    sn.tasks["sn-1"] = {
        "taskId": "sn-1",
        "taskListId": gid,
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
        "taskListId": gid,
        "title": "[2026-014] Vérifier signification",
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

    # Both Inbox-captured tasks were moved to the Athéna list with [2026-014] prefix,
    # and the lassoed task preserved its handwriting deep-link!
    assert sn.tasks["sn-3"]["taskListId"] == gid
    assert sn.tasks["sn-3"]["title"] == "[2026-014] Préparer interrogatoire"
    assert sn.tasks["sn-4"]["taskListId"] == gid
    assert sn.tasks["sn-4"]["title"] == "[2026-014] Demander pièces manquantes"
    assert sn.tasks["sn-4"]["links"] == lasso_link

    # Personal Inbox task was never imported and never touched on Manta!
    assert sn.tasks["sn-personal"]["taskListId"] is None
    assert sn.tasks["sn-personal"]["title"] == "Acheter du lait"


# ── 6. Drain, 30-day completed window, conflicts & fail-closed outages ──


def test_dossier_closure_drains_and_reopen_restores_and_30_day_retention(fake_db, monkeypatch):
    sn = FakeSupernoteClient()
    d = _create_dossier("2026-030", status="actif")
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

    # Day 1: Dec 20 (10 days after completion) -> both pushed.
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2026, 12, 20))
    res = miroir_supernote.executer_synchro(client=sn)
    assert res["created_remote"] == 2
    assert len(sn.tasks) == 2

    # Close dossier -> dossier task drained from Manta, stays open in Athena.
    dossier_model.update_dossier(d["id"], {"status": "fermé"})
    res2 = miroir_supernote.executer_synchro(client=sn)
    assert res2["drained_remote"] == 1
    assert len(sn.tasks) == 1
    assert task_model.get_task_strict(t_open["id"])["status"] == "à_faire"

    # Reopen dossier -> restored to Manta!
    dossier_model.update_dossier(d["id"], {"status": "actif"})
    res3 = miroir_supernote.executer_synchro(client=sn)
    assert res3["created_remote"] == 1
    assert len(sn.tasks) == 2

    # Advance past 30-day retention (Jan 15 = 36 days after Dec 10) -> completed task drained!
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2027, 1, 15))
    res4 = miroir_supernote.executer_synchro(client=sn)
    assert res4["drained_remote"] == 1
    assert len(sn.tasks) == 1
    assert task_model.get_task_strict(t_done["id"])["status"] == "terminée"


def test_simultaneous_conflict_preserves_manta_detail_with_athena_structure(fake_db):
    sn = FakeSupernoteClient()
    t, _ = task_model.create_task({
        "title": "Rédiger défense",
        "description": "Version web",
        "priority": "normale",
    })
    miroir_supernote.executer_synchro(client=sn)
    sn_id = next(iter(sn.tasks))

    # Both sides edit during the same 15-min window:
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

    # Supernote API read failure -> raises, zero Athena cancellations, zero remote deletes.
    with mock.patch.object(sn, "list_tasks", side_effect=SupernoteApiError("http_503", status_code=503)):
        with pytest.raises(SupernoteApiError):
            miroir_supernote.executer_synchro(client=sn)
    assert task_model.get_task_strict(t["id"])["status"] == "à_faire"
    assert sn.delete_task_calls == 0

    # Firestore strict read failure -> raises, zero remote deletes.
    monkeypatch.setattr(
        task_model,
        "list_tasks_without_dossier_strict",
        mock.Mock(side_effect=RuntimeError("firestore down")),
    )
    with pytest.raises(RuntimeError):
        miroir_supernote.executer_synchro(client=sn)
    assert sn.delete_task_calls == 0
    assert len(sn.tasks) == 1
