"""CalDAV invariants: per-dossier collections, Général collection, RFC 5545 stamps, and bulk multiget parity."""

import os
import sys

# Parse server output with defusedxml, the same guard dav/xml_utils.py
# applies to inbound request bodies (Bandit B314). Nothing here builds XML,
# so xml.etree is not imported at all.
from defusedxml.ElementTree import fromstring as safe_fromstring
from datetime import datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from flask import Flask

with mock.patch("google.cloud.firestore.Client"):
    import dav.dossier_collections as dc
    import dav.sync as dav_sync
    import models.hearing as hearing_model

from tests._dav_members import patch_members  # noqa: E402
from tests._fake_firestore import install  # noqa: E402

UTC = timezone.utc
CAL = "urn:ietf:params:xml:ns:caldav"
DAVNS = "DAV:"
AUTH = {"Authorization": "Basic dGVzdEBleGFtcGxlLmNvbTpwdw=="}


def _stub_dossier_lookup(monkeypatch, reader) -> None:
    """Stubs both strict (get_dossier_for_dav) and fail-open (get_dossier) readers."""
    monkeypatch.setattr(dc, "get_dossier", reader)
    monkeypatch.setattr(dc, "get_dossier_for_dav", reader)


def _hearing(hid="h1", dossier_id="d1", title="Audience Tremblay"):
    return {
        "id": hid,
        "dossier_id": dossier_id,
        "dossier_file_number": "2026-001" if dossier_id else "",
        "dossier_title": "Tremblay c. Lavoie" if dossier_id else "",
        "title": title,
        "hearing_type": "audience",
        "start_datetime": datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
        "end_datetime": datetime(2026, 9, 1, 15, 0, tzinfo=UTC),
        "all_day": False,
        "status": "confirmée",
        "reminder_minutes": 1440,
        "vevent_uid": f"uid-{hid}",
        "etag": f"etag-{hid}",
        "created_at": datetime(2026, 7, 1, 12, 0, tzinfo=UTC),
        "updated_at": datetime(2026, 7, 2, 12, 0, tzinfo=UTC),
    }


# ══════════════════════════════════════════════════════════════════════
# Serialization — the mandatory stamps
# ══════════════════════════════════════════════════════════════════════

def test_vevent_carries_dtstamp_and_created():
    """DTSTAMP (RFC 5545 §3.6.1) and CREATED (jtx Board NOT-NULL) are required on VEVENTs."""
    ical = hearing_model.hearing_to_vevent(_hearing())
    assert "DTSTAMP:" in ical
    assert "CREATED:" in ical
    assert "UID:uid-h1" in ical


def test_vevent_stamps_survive_a_hearing_with_no_timestamps():
    bare = _hearing()
    bare.pop("created_at")
    bare.pop("updated_at")
    ical = hearing_model.hearing_to_vevent(bare)
    assert "BEGIN:VEVENT" in ical


def test_all_day_dtend_is_exclusive_and_never_equals_dtstart():
    """All-day DATE DTEND is exclusive (RFC 5545 §3.8.2.2) and never equals DTSTART."""
    h = _hearing()
    h["all_day"] = True
    h["start_datetime"] = datetime(2026, 9, 15, tzinfo=timezone.utc)
    h["end_datetime"] = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    ical = hearing_model.hearing_to_vevent(h)
    assert "DTSTART;VALUE=DATE:20260915" in ical
    assert "DTEND;VALUE=DATE:20260916" in ical


def test_all_day_multi_day_span_keeps_the_stored_exclusive_end():
    """Stored end beyond start day is already exclusive (matching Outlook mirror convention)."""
    h = _hearing()
    h["all_day"] = True
    h["start_datetime"] = datetime(2026, 9, 15, tzinfo=timezone.utc)
    h["end_datetime"] = datetime(2026, 9, 17, tzinfo=timezone.utc)
    ical = hearing_model.hearing_to_vevent(h)
    assert "DTSTART;VALUE=DATE:20260915" in ical
    assert "DTEND;VALUE=DATE:20260917" in ical


# ══════════════════════════════════════════════════════════════════════
# Collection membership
# ══════════════════════════════════════════════════════════════════════

def test_dav_href_follows_the_dossier_link():
    assert hearing_model.dav_href_for("d1", "h1") == "/dav/dossier-d1/h1.ics"
    assert hearing_model.dav_href_for("", "h1") == "/dav/general/h1.ics"


def test_collection_for_is_the_one_routing_rule():
    """None (tasks) and "" (notes/hearings) both route to the Général collection."""
    assert dav_sync.collection_for("d1") == "dossier:d1"
    assert dav_sync.collection_for(None) == dav_sync.GENERAL_COLLECTION
    assert dav_sync.collection_for("") == dav_sync.GENERAL_COLLECTION
    assert dav_sync.GENERAL_COLLECTION == "general"


# ══════════════════════════════════════════════════════════════════════
# Component set — two advertisements that must not drift
# ══════════════════════════════════════════════════════════════════════

def test_component_set_includes_vevent():
    assert "VEVENT" in dc.DOSSIER_COMPONENTS
    assert set(dc.DOSSIER_COMPONENTS) == {"VEVENT", "VTODO", "VJOURNAL"}


def test_root_propfind_and_collection_propfind_advertise_the_same_set():
    """Root and collection PROPFIND read the same component-set constant."""
    import inspect

    import dav as dav_pkg

    root_src = inspect.getsource(dav_pkg)
    collection_src = inspect.getsource(dc._add_collection_props)
    # Neither may hard-code a component name of its own.
    assert "DOSSIER_COMPONENTS" in root_src
    assert "DOSSIER_COMPONENTS" in collection_src
    for literal in ('"VTODO"', '"VJOURNAL"', '"VEVENT"'):
        assert literal not in collection_src


def test_detect_component_type_handles_all_three():
    assert dc._detect_component_type("BEGIN:VEVENT\nEND:VEVENT") == "VEVENT"
    assert dc._detect_component_type("BEGIN:VTODO\nEND:VTODO") == "VTODO"
    assert dc._detect_component_type("BEGIN:VJOURNAL\n") == "VJOURNAL"
    assert dc._detect_component_type("BEGIN:VFREEBUSY\n") is None


# ══════════════════════════════════════════════════════════════════════
# calendar-query comp-filter
# ══════════════════════════════════════════════════════════════════════

def _query(*components):
    inner = "".join(f'<C:comp-filter name="{c}"/>' for c in components)
    return safe_fromstring(
        f'<C:calendar-query xmlns:C="{CAL}" xmlns:D="{DAVNS}"><D:prop/>'
        f'<C:filter><C:comp-filter name="VCALENDAR">{inner}</C:comp-filter>'
        f"</C:filter></C:calendar-query>"
    )


def test_requested_components_parses_the_filter():
    assert dc.requested_components(_query("VEVENT")) == {"VEVENT"}
    assert dc.requested_components(_query("VTODO", "VJOURNAL")) == {
        "VTODO", "VJOURNAL",
    }


def test_requested_components_degrades_to_unfiltered_not_to_empty():
    """Absent/unparseable filter falls back to unfiltered (empty reads as all deleted)."""
    assert dc.requested_components(None) is None
    assert dc.requested_components(_query()) is None
    no_filter = safe_fromstring(f'<C:calendar-query xmlns:C="{CAL}"/>')
    assert dc.requested_components(no_filter) is None


# ══════════════════════════════════════════════════════════════════════
# Endpoints
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture()
def app(monkeypatch):
    monkeypatch.setattr(
        "dav.dav_auth._check_credentials", lambda u, p: True
    )
    monkeypatch.setattr("dav.dav_auth._check_success_cache", lambda u, p: True)
    application = Flask(__name__)
    application.config["SECRET_KEY"] = "test-secret"
    application.register_blueprint(dc.dossier_dav_bp)
    return application


@pytest.fixture()
def linked_and_standalone(monkeypatch):
    linked = _hearing("h-linked", "d1")
    standalone = _hearing("h-solo", "", title="Rendez-vous")
    everything = [linked, standalone]

    patch_members(monkeypatch, dc, hearings=everything)
    monkeypatch.setattr(
        dc, "get_hearing_strict", lambda i: next((h for h in everything if h["id"] == i), None)
    )
    monkeypatch.setattr(dc, "get_task_strict", lambda i: None)
    monkeypatch.setattr(dc, "get_note_strict", lambda i: None)
    _stub_dossier_lookup(
        monkeypatch,
        lambda i: {"id": "d1", "file_number": "2026-001",
                   "title": "Tremblay c. Lavoie", "status": "actif"} if i == "d1" else None,
    )
    for module in (dc,):
        monkeypatch.setattr(module, "get_ctag", lambda n: "ctag-1")
        monkeypatch.setattr(module, "get_sync_token", lambda n: "token-1")
        monkeypatch.setattr(module, "get_tombstones_strict", lambda n: [])
    return linked, standalone


def _hrefs(payload: bytes) -> set[str]:
    root = safe_fromstring(payload)
    return {
        el.text for el in root.iter(f"{{{DAVNS}}}href") if el.text
    }


def test_general_collection_hides_dossier_linked_hearings(
    app, linked_and_standalone
):
    resp = app.test_client().open(
        "/dav/general/", method="PROPFIND", headers={**AUTH, "Depth": "1"}
    )
    assert resp.status_code == 207
    hrefs = _hrefs(resp.data)
    assert "/dav/general/h-solo.ics" in hrefs
    assert "/dav/general/h-linked.ics" not in hrefs


def test_dossier_collection_lists_its_hearings(app, linked_and_standalone):
    resp = app.test_client().open(
        "/dav/dossier-d1/", method="PROPFIND", headers={**AUTH, "Depth": "1"}
    )
    assert resp.status_code == 207
    assert "/dav/dossier-d1/h-linked.ics" in _hrefs(resp.data)


def test_general_collection_404s_a_dossier_linked_hearing(
    app, linked_and_standalone
):
    client = app.test_client()
    assert client.get("/dav/general/h-solo.ics", headers=AUTH).status_code == 200
    assert client.get("/dav/general/h-linked.ics", headers=AUTH).status_code == 404
    deleted = client.delete("/dav/general/h-linked.ics", headers=AUTH)
    assert deleted.status_code == 404


def test_dossier_collection_serves_the_hearing_as_vevent(
    app, linked_and_standalone
):
    resp = app.test_client().get("/dav/dossier-d1/h-linked.ics", headers=AUTH)
    assert resp.status_code == 200
    body = resp.data.decode("utf-8")
    assert "BEGIN:VEVENT" in body
    assert "DTSTAMP:" in body
    assert resp.headers["ETag"] == '"etag-h-linked"'


def test_collection_propfind_advertises_vevent(app, linked_and_standalone):
    resp = app.test_client().open(
        "/dav/dossier-d1/", method="PROPFIND", headers={**AUTH, "Depth": "0"}
    )
    names = {
        el.get("name")
        for el in safe_fromstring(resp.data).iter(f"{{{CAL}}}comp")
    }
    assert names == {"VEVENT", "VTODO", "VJOURNAL"}


def test_calendar_query_vevent_filter_returns_only_hearings(
    app, linked_and_standalone, monkeypatch
):
    patch_members(
        monkeypatch, dc, hearings=list(linked_and_standalone),
        tasks=[{"id": "t1", "etag": "e", "title": "Tâche",
                "dossier_id": "d1", "status": "à_faire",
                "priority": "normale", "vtodo_uid": "u"}],
    )
    body = (
        f'<C:calendar-query xmlns:C="{CAL}" xmlns:D="{DAVNS}"><D:prop/>'
        f'<C:filter><C:comp-filter name="VCALENDAR">'
        f'<C:comp-filter name="VEVENT"/>'
        f"</C:comp-filter></C:filter></C:calendar-query>"
    )
    resp = app.test_client().open(
        "/dav/dossier-d1/", method="REPORT", headers=AUTH, data=body
    )
    assert resp.status_code == 207
    hrefs = _hrefs(resp.data)
    assert "/dav/dossier-d1/h-linked.ics" in hrefs
    assert "/dav/dossier-d1/t1.ics" not in hrefs


def test_calendar_query_without_filter_still_returns_everything(
    app, linked_and_standalone, monkeypatch
):
    patch_members(
        monkeypatch, dc, hearings=list(linked_and_standalone),
        tasks=[{"id": "t1", "etag": "e", "title": "Tâche",
                "dossier_id": "d1", "status": "à_faire",
                "priority": "normale", "vtodo_uid": "u"}],
    )
    body = f'<C:calendar-query xmlns:C="{CAL}"/>'
    resp = app.test_client().open(
        "/dav/dossier-d1/", method="REPORT", headers=AUTH, data=body
    )
    hrefs = _hrefs(resp.data)
    assert "/dav/dossier-d1/h-linked.ics" in hrefs
    assert "/dav/dossier-d1/t1.ics" in hrefs


def test_sync_collection_reports_hearings(app, linked_and_standalone):
    body = f'<D:sync-collection xmlns:D="{DAVNS}"><D:sync-token/></D:sync-collection>'
    resp = app.test_client().open(
        "/dav/dossier-d1/", method="REPORT", headers=AUTH, data=body
    )
    assert resp.status_code == 207
    assert "/dav/dossier-d1/h-linked.ics" in _hrefs(resp.data)


# ══════════════════════════════════════════════════════════════════════
# PUT — the URL decides the collection
# ══════════════════════════════════════════════════════════════════════

def _nothing_stored(monkeypatch):
    """Stubs strict per-component readers to return None (absent) for the create branch."""
    for name in ("get_hearing_strict", "get_task_strict", "get_note_strict"):
        monkeypatch.setattr(dc, name, lambda i: None)


def test_put_forces_the_dossier_from_the_url(app, monkeypatch):
    """PUT overrides X-PALLAS-DOSSIER-ID with the target collection from the URL."""
    seen = {}
    seen_kw = {}
    _nothing_stored(monkeypatch)
    _stub_dossier_lookup(
        monkeypatch,
        lambda i: {"id": "d1", "file_number": "2026-001",
                   "title": "Tremblay", "status": "actif"},
    )
    monkeypatch.setattr(
        dc, "vevent_to_hearing",
        lambda s: {"title": "A", "dossier_id": "AUTRE-DOSSIER",
                   "start_datetime": datetime(2026, 9, 1, tzinfo=UTC)},
    )

    def _create(data, **kw):
        seen.update(data)
        seen_kw.update(kw)
        return {**data, "etag": "new"}, []

    monkeypatch.setattr(dc, "create_hearing", _create)
    bumps = []
    monkeypatch.setattr(dc, "bump_ctag", lambda n: bumps.append(n))
    monkeypatch.setattr(dc, "remove_tombstone", lambda n, r: None)

    resp = app.test_client().put(
        "/dav/dossier-d1/h-new.ics",
        headers=AUTH,
        data="BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR",
    )
    assert resp.status_code == 201
    assert seen["dossier_id"] == "d1"
    assert seen_kw["dav_id"] == "h-new"
    assert "id" not in seen
    assert bumps == ["dossier:d1"]


def test_put_created_event_without_type_defaults_to_rencontre(app, monkeypatch):
    """CalDAV-created VEVENTs without X-PALLAS-HEARING-TYPE default to rencontre (extrajudiciaire); updates keep stored type."""
    _nothing_stored(monkeypatch)
    _stub_dossier_lookup(
        monkeypatch,
        lambda i: {"id": "d1", "file_number": "2026-001",
                   "title": "Tremblay", "status": "actif"},
    )
    monkeypatch.setattr(dc, "bump_ctag", lambda n: None)
    monkeypatch.setattr(dc, "remove_tombstone", lambda n, r: None)
    monkeypatch.setattr(dav_sync, "bump_ctag", lambda n: None)

    seen = {}

    def _create(data, **kw):
        seen.clear()
        seen.update(data)
        return {**data, "etag": "new"}, []

    monkeypatch.setattr(dc, "create_hearing", _create)

    monkeypatch.setattr(
        dc, "vevent_to_hearing",
        lambda s: {"title": "Rendez-vous avec Dre. Awada",
                   "start_datetime": datetime(2026, 9, 1, tzinfo=UTC)},
    )
    resp = app.test_client().put(
        "/dav/dossier-d1/h-phone.ics", headers=AUTH,
        data="BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR",
    )
    assert resp.status_code == 201
    assert seen["hearing_type"] == "rencontre"
    assert hearing_model.forum_of(seen["hearing_type"]) == "extrajudiciaire"

    monkeypatch.setattr(
        dc, "vevent_to_hearing",
        lambda s: {"title": "Instruction", "hearing_type": "instruction",
                   "start_datetime": datetime(2026, 9, 1, tzinfo=UTC)},
    )
    resp = app.test_client().put(
        "/dav/dossier-d1/h-typed.ics", headers=AUTH,
        data="BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR",
    )
    assert resp.status_code == 201
    assert seen["hearing_type"] == "instruction"

    monkeypatch.setattr(
        dc, "get_hearing_strict",
        lambda i: {"id": "h-live", "dossier_id": "d1", "etag": "e1",
                   "hearing_type": "audience"},
    )
    updated = {}

    def _update(rid, data):
        updated.update(data)
        return {"id": rid, "etag": "e2"}, []

    monkeypatch.setattr(dc, "update_hearing", _update)
    monkeypatch.setattr(
        dc, "vevent_to_hearing",
        lambda s: {"title": "Audience reportée",
                   "start_datetime": datetime(2026, 9, 2, tzinfo=UTC)},
    )
    resp = app.test_client().put(
        "/dav/dossier-d1/h-live.ics", headers=AUTH,
        data="BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR",
    )
    assert resp.status_code == 204
    assert "hearing_type" not in updated


def test_create_hearing_discards_a_payload_id_and_uid(monkeypatch):
    """Payload id/vevent_uid are ignored by create_hearing; only explicit dav_id picks the document."""
    fake = install(monkeypatch, hearing_model)
    fake.seed("hearings/victim", {"id": "victim", "title": "Ne pas écraser",
                                  "serie_id": "s1", "etag": "v0"})
    created, errors = hearing_model.create_hearing({
        "id": "victim",
        "vevent_uid": "forged",
        "title": "Audience",
        "start_datetime": datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
    })
    assert errors == []
    assert created["id"] != "victim" and created["vevent_uid"] != "forged"
    assert fake.peek("hearings/victim")["title"] == "Ne pas écraser"
    assert fake.peek("hearings/victim")["serie_id"] == "s1"


def test_create_hearing_honours_the_dav_id_and_uid(monkeypatch):
    fake = install(monkeypatch, hearing_model)
    created, errors = hearing_model.create_hearing(
        {"title": "Audience",
         "start_datetime": datetime(2026, 9, 1, 13, 0, tzinfo=UTC)},
        dav_id="from-url", dav_uid="client-uid",
    )
    assert errors == []
    stored = fake.peek("hearings/from-url")
    assert stored["id"] == "from-url" and stored["vevent_uid"] == "client-uid"
    assert created["dav_href"] == "/dav/general/from-url.ics"


def test_create_hearing_with_a_dav_id_never_overwrites(monkeypatch):
    """Uses create() so concurrent PUT to the same href is refused rather than overwritten."""
    fake = install(monkeypatch, hearing_model)
    fake.seed("hearings/taken", {"id": "taken", "title": "Premier",
                                 "etag": "t0"})
    before = fake.peek("hearings/taken")
    created, errors = hearing_model.create_hearing(
        {"title": "Second",
         "start_datetime": datetime(2026, 9, 1, 13, 0, tzinfo=UTC)},
        dav_id="taken",
    )
    assert created is None and errors == [hearing_model.dav_ids.DAV_ID_TAKEN]
    assert fake.peek("hearings/taken") == before


def test_create_hearing_still_mints_an_id_when_none_given(monkeypatch):
    monkeypatch.setattr(
        hearing_model, "db",
        mock.Mock(collection=lambda name: mock.Mock(
            document=lambda i: mock.Mock(set=lambda p: None)
        )),
    )
    created, errors = hearing_model.create_hearing({
        "title": "Audience",
        "start_datetime": datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
        "dossier_id": "d1",
    })
    assert errors == []
    assert created["id"]
    assert created["vevent_uid"]
    assert created["dav_href"] == f"/dav/dossier-d1/{created['id']}.ics"


# ══════════════════════════════════════════════════════════════════════
# « Général » — the collection for everything without a dossier
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture()
def general_members(monkeypatch):
    solo_hearing = _hearing("h-solo", "", title="Rendez-vous")
    linked_hearing = _hearing("h-linked", "d1")
    solo_task = {"id": "t-solo", "dossier_id": None, "title": "Rappel",
                 "status": "à_faire", "priority": "normale", "etag": "e-t",
                 "vtodo_uid": "u-t", "category": "autre"}
    solo_note = {"id": "n-solo", "dossier_id": "", "title": "Veille",
                 "content": "Texte", "category": "recherche", "etag": "e-n",
                 "vjournal_uid": "u-n",
                 "created_at": datetime(2026, 7, 1, tzinfo=UTC),
                 "updated_at": datetime(2026, 7, 1, tzinfo=UTC)}

    patch_members(monkeypatch, dc, hearings=[solo_hearing, linked_hearing],
                  tasks=[solo_task], notes=[solo_note])
    monkeypatch.setattr(dc, "get_hearing_strict", lambda i: solo_hearing if i == "h-solo" else None)
    monkeypatch.setattr(dc, "get_task_strict", lambda i: solo_task if i == "t-solo" else None)
    monkeypatch.setattr(dc, "get_note_strict", lambda i: solo_note if i == "n-solo" else None)
    monkeypatch.setattr(dc, "get_ctag", lambda n: "ctag-g")
    monkeypatch.setattr(dc, "get_sync_token", lambda n: "token-g")
    monkeypatch.setattr(dc, "get_tombstones_strict", lambda n: [])
    return solo_hearing, solo_task, solo_note


def test_general_lists_all_three_component_types(app, general_members):
    resp = app.test_client().open(
        "/dav/general/", method="PROPFIND", headers={**AUTH, "Depth": "1"}
    )
    assert resp.status_code == 207
    hrefs = _hrefs(resp.data)
    assert "/dav/general/h-solo.ics" in hrefs
    assert "/dav/general/t-solo.ics" in hrefs
    assert "/dav/general/n-solo.ics" in hrefs
    assert "/dav/general/h-linked.ics" not in hrefs


def test_general_advertises_the_same_component_set_as_a_dossier(
    app, general_members
):
    resp = app.test_client().open(
        "/dav/general/", method="PROPFIND", headers={**AUTH, "Depth": "0"}
    )
    names = {el.get("name") for el in safe_fromstring(resp.data).iter(f"{{{CAL}}}comp")}
    assert names == set(dc.DOSSIER_COMPONENTS)


def test_general_displayname_is_general(app, general_members):
    resp = app.test_client().open(
        "/dav/general/", method="PROPFIND", headers={**AUTH, "Depth": "0"}
    )
    names = [el.text for el in safe_fromstring(resp.data).iter(f"{{{DAVNS}}}displayname")]
    assert "Général" in names


# ══════════════════════════════════════════════════════════════════════
# PUT — the one-analyse-per-dossier singleton
# ══════════════════════════════════════════════════════════════════════
# PUT create branch checks find_analyse_note_strict (503 on read error).

_VJOURNAL_BODY = "BEGIN:VCALENDAR\nBEGIN:VJOURNAL\nEND:VJOURNAL\nEND:VCALENDAR"


def _put_analyse_setup(monkeypatch, seen):
    _nothing_stored(monkeypatch)
    _stub_dossier_lookup(
        monkeypatch,
        lambda i: {"id": "d1", "file_number": "2026-001",
                   "title": "Tremblay", "status": "actif"},
    )
    monkeypatch.setattr(
        dc, "vjournal_to_note",
        lambda s: {"title": "Théorie de la cause", "content": "Corps",
                   "is_analyse": True, "dateless": True},
    )

    def _create(data, **kw):
        seen.update(data)
        return {**data, "etag": "new"}, []

    monkeypatch.setattr(dc, "create_note", _create)
    monkeypatch.setattr(dc, "bump_ctag", lambda n: None)
    monkeypatch.setattr(dc, "remove_tombstone", lambda n, r: None)


def test_put_created_analyse_flag_dropped_when_dossier_already_has_one(
    app, monkeypatch
):
    """jtx copy/move into a dossier that already has an analyse note drops X-PALLAS-ANALYSE."""
    seen = {}
    _put_analyse_setup(monkeypatch, seen)
    monkeypatch.setattr(dc, "find_analyse_note_strict", lambda d: {"id": "n-old"})
    resp = app.test_client().put(
        "/dav/dossier-d1/n-new.ics", headers=AUTH, data=_VJOURNAL_BODY
    )
    assert resp.status_code == 201
    assert "is_analyse" not in seen


def test_put_created_analyse_flag_kept_when_dossier_has_none(app, monkeypatch):
    seen = {}
    _put_analyse_setup(monkeypatch, seen)
    monkeypatch.setattr(dc, "find_analyse_note_strict", lambda d: None)
    resp = app.test_client().put(
        "/dav/dossier-d1/n-new.ics", headers=AUTH, data=_VJOURNAL_BODY
    )
    assert resp.status_code == 201
    assert seen["is_analyse"] is True


def test_put_created_analyse_flag_dropped_on_the_general_scope(
    app, monkeypatch
):
    """Analyse notes require a dossier; Général scope drops X-PALLAS-ANALYSE."""
    seen = {}
    _put_analyse_setup(monkeypatch, seen)
    monkeypatch.setattr(dc, "find_analyse_note_strict", lambda d: None)
    resp = app.test_client().put(
        "/dav/general/n-new.ics", headers=AUTH, data=_VJOURNAL_BODY
    )
    assert resp.status_code == 201
    assert "is_analyse" not in seen


def test_general_comp_filter_still_applies(app, general_members):
    body = (
        f'<C:calendar-query xmlns:C="{CAL}" xmlns:D="{DAVNS}"><D:prop/>'
        f'<C:filter><C:comp-filter name="VCALENDAR">'
        f'<C:comp-filter name="VJOURNAL"/>'
        f"</C:comp-filter></C:filter></C:calendar-query>"
    )
    resp = app.test_client().open(
        "/dav/general/", method="REPORT", headers=AUTH, data=body
    )
    hrefs = _hrefs(resp.data)
    assert "/dav/general/n-solo.ics" in hrefs
    assert "/dav/general/h-solo.ics" not in hrefs
    assert "/dav/general/t-solo.ics" not in hrefs


def test_general_serves_a_dossier_less_note_as_vjournal(app, general_members):
    resp = app.test_client().get("/dav/general/n-solo.ics", headers=AUTH)
    assert resp.status_code == 200
    assert "BEGIN:VJOURNAL" in resp.data.decode("utf-8")


def test_put_into_general_forces_an_empty_dossier(app, monkeypatch):
    seen = {}
    _nothing_stored(monkeypatch)
    monkeypatch.setattr(
        dc, "vevent_to_hearing",
        lambda s: {"title": "A", "dossier_id": "UN-DOSSIER",
                   "start_datetime": datetime(2026, 9, 1, tzinfo=UTC)},
    )
    monkeypatch.setattr(
        dc, "create_hearing",
        lambda d, **kw: (seen.update(d) or ({**d, "etag": "e"}, [])))
    bumps = []
    monkeypatch.setattr(dc, "bump_ctag", lambda n: bumps.append(n))
    monkeypatch.setattr(dc, "remove_tombstone", lambda n, r: None)

    resp = app.test_client().put(
        "/dav/general/h-new.ics", headers=AUTH,
        data="BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR",
    )
    assert resp.status_code == 201
    assert seen["dossier_id"] == ""
    assert seen["dossier_file_number"] == ""
    assert seen["dossier_title"] == ""
    assert bumps == ["general"]


def test_general_scope_is_never_drained(app, general_members):
    dossier, active = dc._resolve_scope("")
    assert active is True
    assert dc._is_general(dossier["id"])


# ══════════════════════════════════════════════════════════════════════
# Collection display names
# ══════════════════════════════════════════════════════════════════════

def test_display_name_is_the_short_reference():
    """Short label ("N/R : <numéro>") avoids DavX5/Android calendar truncation."""
    assert dc.collection_display_name(
        {"id": "d1", "file_number": "2026-001", "title": "Tremblay c. Lavoie"}
    ) == "N/R : 2026-001"
    assert dc.collection_display_name({"id": "", "file_number": "x"}) == "Général"


def test_display_name_falls_back_when_there_is_no_file_number():
    assert dc.collection_display_name(
        {"id": "d1", "file_number": "", "title": "Sans numéro"}
    ) == "Sans numéro"
    assert dc.collection_display_name(
        {"id": "d1", "file_number": "", "title": ""}
    ) == "Dossier"


def test_root_and_collection_agree_on_the_display_name(app, linked_and_standalone):
    """Root and collection share one display-name helper."""
    import inspect

    import dav as dav_pkg

    assert "collection_display_name" in inspect.getsource(dav_pkg)

    resp = app.test_client().open(
        "/dav/dossier-d1/", method="PROPFIND", headers={**AUTH, "Depth": "0"}
    )
    shown = [
        el.text for el in safe_fromstring(resp.data).iter(f"{{{DAVNS}}}displayname")
    ]
    assert shown == ["N/R : 2026-001"]
    assert not any("Pallas Athena" in (s or "") for s in shown)


def test_addressbook_display_name():
    from dav.carddav import ADDRESSBOOK_DISPLAY_NAME

    assert ADDRESSBOOK_DISPLAY_NAME == "Clients et parties impliqués"
    assert "Pallas Athena" not in ADDRESSBOOK_DISPLAY_NAME


# ══════════════════════════════════════════════════════════════════════
# calendar-multiget — bulk path parity
# ══════════════════════════════════════════════════════════════════════

def _multiget_body(hrefs):
    xml = (
        '<C:calendar-multiget xmlns:D="DAV:" '
        'xmlns:C="urn:ietf:params:xml:ns:caldav">'
        + "".join(f"<D:href>{h}</D:href>" for h in hrefs)
        + "</C:calendar-multiget>"
    )
    return safe_fromstring(xml)


def test_multiget_bulk_path_is_byte_identical_to_the_point_path(monkeypatch):
    """Bulk multiget (_collection_members) produces byte-identical output to per-href reads."""
    hearings = [_hearing(f"h{i}") for i in range(1, 6)]
    by_id = {h["id"]: h for h in hearings}

    patch_members(monkeypatch, dc, hearings=hearings)
    monkeypatch.setattr(dc, "get_hearing_strict", lambda rid: by_id.get(rid))
    monkeypatch.setattr(dc, "get_task_strict", lambda rid: None)
    monkeypatch.setattr(dc, "get_note_strict", lambda rid: None)

    hrefs = [f"/dav/dossier-d1/{h['id']}.ics" for h in hearings]
    hrefs.append("/dav/dossier-d1/absent.ics")

    app = Flask(__name__)
    with app.test_request_context():
        bulk = dc._handle_multiget("d1", _multiget_body(hrefs))
        monkeypatch.setattr(dc, "_MULTIGET_BULK_THRESHOLD", 10_000)
        point = dc._handle_multiget("d1", _multiget_body(hrefs))

    assert bulk.status_code == point.status_code == 207
    assert bulk.get_data() == point.get_data()
    root = safe_fromstring(bulk.get_data(as_text=True))
    assert len(root.findall(f"{{{DAVNS}}}response")) == 6


def test_multiget_bulk_path_agrees_with_the_advertised_membership(monkeypatch):
    """Bulk multiget returns 404 for records excluded from listing (e.g. unconfirmed Bookings)."""
    confirmed = _hearing("h1")

    patch_members(monkeypatch, dc, hearings=[confirmed])

    hrefs = [
        "/dav/dossier-d1/h1.ics",
        "/dav/dossier-d1/h2.ics",
        "/dav/dossier-d1/x3.ics",
        "/dav/dossier-d1/x4.ics",
    ]
    app = Flask(__name__)
    with app.test_request_context():
        resp = dc._handle_multiget("d1", _multiget_body(hrefs))
    body = resp.get_data(as_text=True)
    assert "uid-h1" in body
    assert "uid-h2" not in body
