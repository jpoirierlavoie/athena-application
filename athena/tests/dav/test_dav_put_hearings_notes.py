"""CalDAV PUT invariants for VEVENT/VJOURNAL: strict existence check (503), create-only dav_id, post-write relocate_resource, and task suffix strip."""

import logging
import os
import sys
from datetime import datetime, timezone
from unittest import mock

import pytest
from defusedxml.ElementTree import fromstring as safe_fromstring
from google.api_core import exceptions as gexc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import dav.dossier_collections as dc
    import dav.sync as dav_sync
    from models import hearing as hearing_model
    from models import note as note_model
    from models import task as task_model

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402

# Imported before fake-store installation so sys.modules sweep patches each module's db.
_ = (dav_sync, hearing_model)

UTC = timezone.utc
AUTH = {"Authorization": "Basic dGVzdEBleGFtcGxlLmNvbTpwdw=="}
RID = "7b1d2c3e-4f50-4a61-8b72-9c83d4e5f601"
HREF = f"/dav/dossier-d1/{RID}.ics"
SUFFIX_D1 = "Dossier: 2026-001 - Tremblay c. Lavoie"


def _ics(*component_lines: str, kind: str = "VEVENT") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DAVx5//FR",
             f"BEGIN:{kind}", *component_lines, f"END:{kind}",
             "END:VCALENDAR", ""]
    return "\r\n".join(lines)


def _vevent(uid: str = "phone-evt-uid", summary: str = "Rendez-vous",
            start: str = "20261015T130000Z",
            end: str = "20261015T140000Z") -> str:
    return _ics(f"UID:{uid}", "DTSTAMP:20260926T120000Z",
                "CREATED:20260926T120000Z", f"SUMMARY:{summary}",
                f"DTSTART:{start}", f"DTEND:{end}")


def _vjournal(uid: str = "phone-note-uid", summary: str = "Appel du client",
              description: str = "Il rappellera lundi.") -> str:
    return _ics(f"UID:{uid}", "DTSTAMP:20260926T120000Z",
                "CREATED:20260926T120000Z", "DTSTART:20260926T120000Z",
                f"SUMMARY:{summary}", f"DESCRIPTION:{description}",
                kind="VJOURNAL")


def _vtodo(uid: str = "phone-todo-uid", summary: str = "Appeler le greffe") -> str:
    return _ics(f"UID:{uid}", "DTSTAMP:20260926T120000Z",
                "CREATED:20260926T120000Z", f"SUMMARY:{summary}",
                "STATUS:NEEDS-ACTION", kind="VTODO")


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n == "dav.sync")
            and getattr(m, "db", None) is not None]


@pytest.fixture
def fake(monkeypatch):
    fake = install(monkeypatch, *_fake_modules())
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001",
                              "title": "Tremblay c. Lavoie", "status": "actif"})
    fake.seed("dossiers/d2", {"id": "d2", "file_number": "2026-002",
                              "title": "Gagnon c. Roy", "status": "actif"})
    for name in ("dossier:d1", "dossier:d2", "general"):
        fake.seed(f"dav_sync/{name}", {"ctag": f"c0-{name}",
                                       "sync_token": f"c0-{name}"})
    return fake


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setattr("dav.dav_auth._check_credentials", lambda u, p: True)
    monkeypatch.setattr("dav.dav_auth._check_success_cache", lambda u, p: True)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.register_blueprint(dc.dossier_dav_bp)
    return app.test_client()


def _put(client, href: str, body: str, **headers):
    return client.put(href, data=body.encode("utf-8"),
                      headers={**AUTH, "Content-Type": "text/calendar",
                               **headers})


def _fail_reads_of(monkeypatch, fake, path: str) -> None:
    """Injects transport read errors for *path* only."""
    server = fake._fake_server
    real = server.batch_get_documents

    def failing(request, metadata=None, **kwargs):
        if path in [server.doc_rel(n) for n in request["documents"]]:
            raise gexc.ServiceUnavailable("injected read failure")
        return real(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "batch_get_documents", failing)


def _ctag(fake, name: str) -> str:
    return fake.peek(f"dav_sync/{name}")["ctag"]


def _tombstones(fake, name: str) -> set[str]:
    return set(fake.peek_collection(f"dav_sync/{name}/tombstones"))


# ══════════════════════════════════════════════════════════════════════
# 1. A failed read is a 503 — never a create that overwrites
# ══════════════════════════════════════════════════════════════════════

_STORED_HEARING = {
    "id": RID, "title": "Rencontre hebdomadaire", "hearing_type": "rencontre",
    "status": "confirmée", "all_day": False,
    "start_datetime": datetime(2026, 10, 15, 13, tzinfo=UTC),
    "end_datetime": datetime(2026, 10, 15, 14, tzinfo=UTC),
    "dossier_id": "d1", "dossier_file_number": "2026-001",
    "dossier_title": "Tremblay c. Lavoie", "vevent_uid": "phone-evt-uid",
    "serie_id": "serie-1", "serie_rule": {"freq": "hebdomadaire"},
    "source": "", "confirmation": "", "etag": "e0",
}

_STORED_NOTE = {
    "id": RID, "title": "Appel du client", "content": "Texte du juriste.",
    "category": "appel", "pinned": True, "dossier_id": "d1",
    "dossier_file_number": "2026-001", "dossier_title": "Tremblay c. Lavoie",
    "vjournal_uid": "phone-note-uid", "etag": "n0",
}


def test_a_phone_edit_during_a_read_failure_never_replaces_the_event(
    fake, client, monkeypatch
):
    fake.seed(f"hearings/{RID}", dict(_STORED_HEARING))
    before = fake.peek(f"hearings/{RID}")
    _fail_reads_of(monkeypatch, fake, f"hearings/{RID}")
    resp = _put(client, HREF, _vevent(summary="Rencontre déplacée"))
    assert resp.status_code == 503
    assert resp.headers.get("Retry-After")
    assert fake.peek(f"hearings/{RID}") == before


def test_a_phone_edit_during_a_read_failure_never_replaces_the_note(
    fake, client, monkeypatch
):
    fake.seed(f"notes/{RID}", dict(_STORED_NOTE))
    before = fake.peek(f"notes/{RID}")
    _fail_reads_of(monkeypatch, fake, f"notes/{RID}")
    resp = _put(client, HREF, _vjournal(description="Remplacé ?"))
    assert resp.status_code == 503
    assert fake.peek(f"notes/{RID}") == before


def test_a_phone_task_edit_during_a_read_failure_is_a_503_not_a_412(
    fake, client, monkeypatch
):
    """Strict read failure returns 503 (retryable by DavX5) rather than falling into create() 412."""
    fake.seed(f"tasks/{RID}", {"id": RID, "title": "Existante",
                               "status": "à_faire", "vtodo_uid": "u0",
                               "dossier_id": "d1", "etag": "t0"})
    before = fake.peek(f"tasks/{RID}")
    _fail_reads_of(monkeypatch, fake, f"tasks/{RID}")
    resp = _put(client, HREF, _vtodo())
    assert resp.status_code == 503
    assert fake.peek(f"tasks/{RID}") == before


def test_a_failed_strict_read_is_an_error_line_never_silent(
    fake, client, monkeypatch, caplog
):
    """503 strict-read failures log at ERROR so unreadable/corrupt stored docs are distinguishable."""
    fake.seed(f"hearings/{RID}", dict(_STORED_HEARING))
    _fail_reads_of(monkeypatch, fake, f"hearings/{RID}")
    with caplog.at_level(logging.ERROR, logger="pallas.unexpected"):
        assert _put(client, HREF, _vevent()).status_code == 503
    errors = [r for r in caplog.records
              if r.name == "pallas.unexpected"
              and "dav put strict read failed" in r.getMessage()]
    assert len(errors) == 1
    assert errors[0].json_fields["component"] == "VEVENT"
    assert errors[0].json_fields["check"] == "existing"
    assert errors[0].json_fields["dossier_id"] == "d1"
    assert RID not in errors[0].getMessage()


def test_a_failed_read_of_another_component_blocks_the_create(
    fake, client, monkeypatch
):
    """Cross-component existence check reads strictly to prevent shadowing."""
    _fail_reads_of(monkeypatch, fake, f"notes/{RID}")
    resp = _put(client, HREF, _vevent())
    assert resp.status_code == 503
    assert fake.peek_collection("hearings") == {}


# ══════════════════════════════════════════════════════════════════════
# 2. The create keeps the URL id and the phone UID — through create()
# ══════════════════════════════════════════════════════════════════════


def test_a_phone_created_event_is_served_back_at_its_own_href(fake, client):
    resp = _put(client, HREF, _vevent())
    assert resp.status_code == 201
    stored = fake.peek(f"hearings/{RID}")
    assert stored["id"] == RID and stored["vevent_uid"] == "phone-evt-uid"
    assert stored["dossier_id"] == "d1"
    assert stored["hearing_type"] == "rencontre"
    assert list(fake.peek_collection("hearings")) == [RID]
    got = client.get(HREF, headers=AUTH)
    assert got.status_code == 200
    assert "UID:phone-evt-uid" in got.get_data(as_text=True)
    assert got.headers["ETag"] == resp.headers["ETag"]


def test_a_phone_created_note_is_served_back_at_its_own_href(fake, client):
    resp = _put(client, HREF, _vjournal())
    assert resp.status_code == 201
    stored = fake.peek(f"notes/{RID}")
    assert stored["id"] == RID and stored["vjournal_uid"] == "phone-note-uid"
    got = client.get(HREF, headers=AUTH)
    assert got.status_code == 200
    assert "UID:phone-note-uid" in got.get_data(as_text=True)
    assert got.headers["ETag"] == resp.headers["ETag"]


@pytest.mark.parametrize("collection, body, reader, stored", [
    ("hearings", _vevent(summary="Second"), "get_hearing_strict",
     _STORED_HEARING),
    ("notes", _vjournal(summary="Second"), "get_note_strict", _STORED_NOTE),
], ids=["vevent", "vjournal"])
def test_a_create_racing_a_stored_resource_is_refused_never_overwritten(
    fake, client, monkeypatch, collection, body, reader, stored
):
    fake.seed(f"{collection}/{RID}", dict(stored))
    before = fake.peek(f"{collection}/{RID}")
    monkeypatch.setattr(dc, reader, lambda i: None)
    resp = _put(client, HREF, body)
    assert resp.status_code == 412
    assert fake.peek(f"{collection}/{RID}") == before


@pytest.mark.parametrize("body, collection", [
    (_vevent(), "hearings"), (_vjournal(), "notes"),
], ids=["vevent", "vjournal"])
@pytest.mark.parametrize("bad", ["__reserved__", "x" * 129],
                         ids=["reserved", "too-long"])
def test_an_unusable_resource_name_is_refused_before_any_write(
    fake, client, body, collection, bad
):
    resp = _put(client, f"/dav/dossier-d1/{bad}.ics", body)
    assert resp.status_code == 400
    assert fake.peek_collection(collection) == {}


@pytest.mark.parametrize("held_by, body, collection", [
    ("tasks", _vevent(), "hearings"),
    ("notes", _vevent(), "hearings"),
    ("tasks", _vjournal(), "notes"),
    ("hearings", _vjournal(), "notes"),
], ids=["vevent-over-task", "vevent-over-note", "vjournal-over-task",
        "vjournal-over-hearing"])
def test_a_create_under_an_id_another_component_holds_is_refused(
    fake, client, held_by, body, collection
):
    """Shared href space across task/note/event refuses cross-component id collision."""
    fake.seed(f"{held_by}/{RID}", {"id": RID, "title": "Déjà là",
                                   "dossier_id": "d1", "etag": "x0"})
    resp = _put(client, HREF, body)
    assert resp.status_code == 412
    assert fake.peek_collection(collection) == {}


def test_create_note_without_a_dav_id_never_honours_a_caller_id(fake):
    """Only explicit dav_id picks note document id; payload id/vjournal_uid is ignored."""
    fake.seed("notes/victim", {"id": "victim", "title": "Ne pas écraser",
                               "etag": "v0"})
    doc, errors = note_model.create_note({
        "id": "victim", "vjournal_uid": "forged", "title": "T",
        "content": "C", "category": "autre", "dossier_id": "d1"})
    assert errors == []
    assert doc["id"] != "victim" and doc["vjournal_uid"] != "forged"
    assert fake.peek("notes/victim")["title"] == "Ne pas écraser"


def test_create_note_keeps_a_vjournal_dtstart_as_its_creation_date(fake):
    when = datetime(2026, 9, 1, 15, tzinfo=UTC)
    doc, errors = note_model.create_note(
        {"title": "T", "content": "C", "category": "autre",
         "created_at": when}, dav_id="n-1")
    assert errors == []
    assert fake.peek("notes/n-1")["created_at"] == when


# ══════════════════════════════════════════════════════════════════════
# 3. The move — relocate_resource, after the write
# ══════════════════════════════════════════════════════════════════════


def test_a_note_put_into_another_collection_tombstones_the_old_one(
    fake, client
):
    fake.seed(f"notes/{RID}", dict(_STORED_NOTE))
    old_ctag = _ctag(fake, "dossier:d1")
    resp = _put(client, f"/dav/dossier-d2/{RID}.ics", _vjournal())
    assert resp.status_code == 204
    assert fake.peek(f"notes/{RID}")["dossier_id"] == "d2"
    assert RID in _tombstones(fake, "dossier:d1")
    assert _ctag(fake, "dossier:d1") != old_ctag
    assert RID not in _tombstones(fake, "dossier:d2")


def _sync_report(client, collection_href: str, token: str) -> dict[str, str]:
    """Extracts href -> status line from a sync-collection REPORT body."""
    body = (f'<D:sync-collection xmlns:D="DAV:"><D:sync-token>{token}'
            f'</D:sync-token><D:prop><D:getetag/></D:prop></D:sync-collection>')
    resp = client.open(collection_href, method="REPORT", headers=AUTH,
                       data=body)
    assert resp.status_code == 207
    root = safe_fromstring(resp.data)
    out = {}
    for r in root.iter("{DAV:}response"):
        href = r.find("{DAV:}href").text
        status = r.find("{DAV:}status")
        if status is None:
            status = r.find("{DAV:}propstat/{DAV:}status")
        out[href] = status.text if status is not None else ""
    return out


def test_the_old_collection_reports_the_moved_note_deleted(fake, client):
    fake.seed(f"notes/{RID}", dict(_STORED_NOTE))
    href = f"/dav/dossier-d2/{RID}.ics"
    assert _put(client, href, _vjournal()).status_code == 204
    old = _sync_report(client, "/dav/dossier-d1/", "c0-dossier:d1")
    assert "404" in old[f"/dav/dossier-d1/{RID}.ics"]
    new = _sync_report(client, "/dav/dossier-d2/", "c0-dossier:d2")
    assert "200" in new[href]


def test_a_hearing_put_into_another_collection_moves_it(fake, client):
    fake.seed(f"hearings/{RID}", dict(_STORED_HEARING))
    fake.seed(f"dav_sync/dossier:d2/tombstones/{RID}",
              {"deleted_at": datetime(2026, 9, 20, tzinfo=UTC),
               "sync_token": "old"})
    resp = _put(client, f"/dav/dossier-d2/{RID}.ics", _vevent())
    assert resp.status_code == 204
    assert fake.peek(f"hearings/{RID}")["dossier_id"] == "d2"
    assert RID in _tombstones(fake, "dossier:d1")
    # Clears stale tombstone in target collection so one REPORT never lists live and deleted.
    assert RID not in _tombstones(fake, "dossier:d2")


def test_a_refused_move_leaves_the_old_collection_untouched(fake, client):
    """Move tombstones old collection only after update succeeds."""
    fake.seed(f"hearings/{RID}", dict(_STORED_HEARING))
    old_ctag = _ctag(fake, "dossier:d1")
    resp = _put(client, f"/dav/dossier-d2/{RID}.ics",
                _vevent(start="20261015T140000Z", end="20261015T130000Z"))
    assert resp.status_code == 422
    assert fake.peek(f"hearings/{RID}")["dossier_id"] == "d1"
    assert _tombstones(fake, "dossier:d1") == set()
    assert _ctag(fake, "dossier:d1") == old_ctag


def test_an_edit_in_place_bumps_one_collection_only(fake, client):
    fake.seed(f"notes/{RID}", dict(_STORED_NOTE))
    before = {n: _ctag(fake, n) for n in ("dossier:d1", "dossier:d2", "general")}
    assert _put(client, HREF, _vjournal()).status_code == 204
    after = {n: _ctag(fake, n) for n in before}
    assert [n for n in before if before[n] != after[n]] == ["dossier:d1"]
    assert _tombstones(fake, "dossier:d1") == set()


# ══════════════════════════════════════════════════════════════════════
# 4. The task's « Dossier: … » line, on the CREATE branch
# ══════════════════════════════════════════════════════════════════════


def _stored_task(fake, description: str) -> dict:
    doc, errors = task_model.create_task({
        "title": "Préparer la requête", "description": description,
        "dossier_id": "d1", "dossier_file_number": "2026-001",
        "dossier_title": "Tremblay c. Lavoie",
    })
    assert errors == []
    return doc


def test_a_jtx_move_does_not_carry_the_old_dossier_line(fake, client):
    """jtx move creates under a new href with served description; strips exact dossier footer."""
    doc = _stored_task(fake, "Rédiger le projet")
    served = client.get(f"/dav/dossier-d1/{doc['id']}.ics", headers=AUTH)
    body = served.get_data(as_text=True)
    assert SUFFIX_D1 in body.replace("\r\n ", "")
    new_id = "0e0f1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b"
    resp = _put(client, f"/dav/dossier-d2/{new_id}.ics", body)
    assert resp.status_code == 201
    moved = fake.peek(f"tasks/{new_id}")
    assert moved["dossier_id"] == "d2"
    assert moved["description"] == "Rédiger le projet"


def test_a_created_task_keeps_a_lawyer_text_that_only_resembles_the_line(
    fake, client
):
    text = f"Voir la lettre ({SUFFIX_D1})"
    body = _ics("UID:u-lawyer", "DTSTAMP:20260926T120000Z",
                "SUMMARY:Lettre", f"DESCRIPTION:{text}",
                "X-PALLAS-DOSSIER-ID:d1", kind="VTODO")
    new_id = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    assert _put(client, f"/dav/dossier-d2/{new_id}.ics", body).status_code == 201
    assert fake.peek(f"tasks/{new_id}")["description"] == text


def test_a_created_task_from_an_unreadable_dossier_strips_nothing(
    fake, client, monkeypatch
):
    """Unreadable source dossier leaves description untouched rather than guessing."""
    escaped = f"Texte\\n\\n{SUFFIX_D1}"
    body = _ics("UID:u-x", "DTSTAMP:20260926T120000Z", "SUMMARY:T",
                f"DESCRIPTION:{escaped}", "X-PALLAS-DOSSIER-ID:d-disparu",
                kind="VTODO")
    new_id = "2b3c4d5e-6f70-4a8b-9c0d-1e2f3a4b5c6d"
    assert _put(client, f"/dav/dossier-d2/{new_id}.ics", body).status_code == 201
    assert fake.peek(f"tasks/{new_id}")["description"] == f"Texte\n\n{SUFFIX_D1}"
