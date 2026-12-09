"""CalDAV VEVENT round-trip invariants: X-PALLAS status preservation and DESCRIPTION metadata-block stripping."""

import os
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import dav.dossier_collections as dc
    import dav.sync as dav_sync
    import models.hearing as h

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402

# Imported before fake-store installation so sys.modules sweep patches each module's db.
_ = (dav_sync,)

UTC = timezone.utc
AUTH = {"Authorization": "Basic dGVzdEBleGFtcGxlLmNvbTpwdw=="}
START = datetime(2026, 10, 15, 13, tzinfo=UTC)


def _hearing(**over) -> dict:
    base = {
        "id": "h1", "vevent_uid": "uid-h1", "title": "Audience",
        "hearing_type": "audience", "dossier_id": "d1",
        "dossier_file_number": "2026-001", "dossier_title": "Tremblay c. Lavoie",
        "start_datetime": START, "end_datetime": START + timedelta(hours=1),
        "all_day": False, "status": "confirmée", "modalite": "présentiel",
        "created_at": datetime(2026, 9, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 9, 2, tzinfo=UTC),
    }
    base.update(over)
    return base


def _replace_line(ical: str, prefix: str, new: str | None) -> str:
    out = []
    for line in ical.split("\r\n"):
        if line.startswith(prefix):
            if new is not None:
                out.append(new)
            continue
        out.append(line)
    return "\r\n".join(out)


# ══════════════════════════════════════════════════════════════════════
# Le statut
# ══════════════════════════════════════════════════════════════════════


def test_the_status_map_covers_the_whole_status_domain():
    assert set(h._DAV_STATUS) == set(h.VALID_STATUSES)
    assert set(h._DAV_STATUS_REVERSE.values()) <= set(h.VALID_STATUSES)


@pytest.mark.parametrize("status", h.VALID_STATUSES)
def test_every_status_survives_the_round_trip(status):
    ical = h.hearing_to_vevent(_hearing(status=status))
    assert h.vevent_to_hearing(ical)["status"] == status


def test_the_exact_status_is_emitted_beside_the_standard_one():
    ical = h.hearing_to_vevent(_hearing(status="reportée"))
    assert "STATUS:TENTATIVE" in ical
    assert "X-PALLAS-STATUS:reportée" in ical


@pytest.mark.parametrize("stored, phone_status, expected", [
    ("reportée", "CONFIRMED", "confirmée"),
    ("reportée", "CANCELLED", "annulée"),
    ("terminée", "TENTATIVE", "à_confirmer"),
    ("terminée", "CANCELLED", "annulée"),
    ("annulée", "CONFIRMED", "confirmée"),
])
def test_a_status_changed_on_the_phone_wins_over_the_stale_x_property(
    stored, phone_status, expected
):
    """When client changes STATUS away from X-PALLAS-STATUS, client STATUS wins."""
    ical = _replace_line(h.hearing_to_vevent(_hearing(status=stored)),
                         "STATUS:", f"STATUS:{phone_status}")
    assert f"X-PALLAS-STATUS:{stored}" in ical
    assert h.vevent_to_hearing(ical)["status"] == expected


def test_an_absent_status_omits_the_key_whatever_the_x_property_says():
    ical = _replace_line(h.hearing_to_vevent(_hearing(status="reportée")),
                         "STATUS:", None)
    assert "X-PALLAS-STATUS:reportée" in ical
    assert "status" not in h.vevent_to_hearing(ical)


def test_without_the_x_property_status_reads_as_before():
    ical = _replace_line(h.hearing_to_vevent(_hearing(status="terminée")),
                         "X-PALLAS-STATUS:", None)
    assert h.vevent_to_hearing(ical)["status"] == "confirmée"


def test_an_unknown_x_status_is_ignored():
    ical = _replace_line(h.hearing_to_vevent(_hearing(status="reportée")),
                         "X-PALLAS-STATUS:", "X-PALLAS-STATUS:inventée")
    assert h.vevent_to_hearing(ical)["status"] == "à_confirmer"


def test_a_decomposed_x_status_is_still_recognized():
    """Accepts NFD-decomposed accents from Android (e.g. reportée)."""
    nfd = unicodedata.normalize("NFD", "reportée")
    assert nfd != "reportée"
    ical = _replace_line(h.hearing_to_vevent(_hearing(status="reportée")),
                         "X-PALLAS-STATUS:", f"X-PALLAS-STATUS:{nfd}")
    assert h.vevent_to_hearing(ical)["status"] == "reportée"


# ── Par la vraie route ──────────────────────────────────────────────────


@pytest.fixture
def fake(monkeypatch):
    modules = [m for n, m in sorted(sys.modules.items())
               if (n.startswith("models.") or n == "dav.sync")
               and getattr(m, "db", None) is not None]
    fake = install(monkeypatch, *modules)
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001",
                              "title": "Tremblay c. Lavoie", "status": "actif"})
    return fake


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setattr("dav.dav_auth._check_credentials", lambda u, p: True)
    monkeypatch.setattr("dav.dav_auth._check_success_cache", lambda u, p: True)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.register_blueprint(dc.dossier_dav_bp)
    return app.test_client()


def _round_trip(client, href: str, edit=None) -> None:
    got = client.get(href, headers=AUTH)
    assert got.status_code == 200
    body = got.get_data(as_text=True)
    if edit:
        body = edit(body)
    resp = client.put(href, data=body.encode("utf-8"),
                      headers={**AUTH, "Content-Type": "text/calendar",
                               "If-Match": got.headers["ETag"]})
    assert resp.status_code == 204, resp.get_data(as_text=True)


@pytest.mark.parametrize("status", ["reportée", "terminée"])
def test_a_phone_edit_keeps_a_postponed_or_finished_hearing_status(
    fake, client, status
):
    fake.seed("hearings/h1", _hearing(status=status, etag="e0"))
    _round_trip(client, "/dav/dossier-d1/h1.ics",
                edit=lambda b: b.replace("SUMMARY:Audience",
                                         "SUMMARY:Audience (salle 2.08)"))
    stored = fake.peek("hearings/h1")
    assert stored["title"] == "Audience (salle 2.08)"
    assert stored["status"] == status


def test_a_status_changed_on_the_phone_reaches_the_store(fake, client):
    fake.seed("hearings/h1", _hearing(status="reportée", etag="e0"))
    _round_trip(client, "/dav/dossier-d1/h1.ics",
                edit=lambda b: b.replace("STATUS:TENTATIVE",
                                         "STATUS:CONFIRMED"))
    assert fake.peek("hearings/h1")["status"] == "confirmée"


# ══════════════════════════════════════════════════════════════════════
# Le suffixe de DESCRIPTION
# ══════════════════════════════════════════════════════════════════════

VISIO = "https://teams.example.com/l/meetup?a=1,2;b=3"
BLOCK = "\n".join([
    "Dossier: 2026-001 - Tremblay c. Lavoie",
    "Type: Audience",
    "Modalité: Visioconférence",
    f"Visioconférence: {VISIO}",
    "Cour: Cour supérieure",
    "Juge: Hon. Roy",
])


def _visio(**over) -> dict:
    return _hearing(modalite="visioconférence", conference_uri=VISIO,
                    court="Cour supérieure", judge="Hon. Roy", **over)


def _description(ical: str) -> str:
    import icalendar
    for comp in icalendar.Calendar.from_ical(ical).walk():
        if comp.name == "VEVENT":
            return str(comp.get("description") or "")
    return ""


def test_the_serializer_and_the_stripper_share_one_block():
    hearing = _visio(notes="Apporter les pièces")
    assert h.dav_description_suffix(hearing) == BLOCK
    assert _description(h.hearing_to_vevent(hearing)) == (
        f"Apporter les pièces\n{BLOCK}")
    assert h.dav_description_suffix({"title": "T"}) == ""


def test_the_visio_line_is_still_served_to_the_phone():
    """DESCRIPTION keeps serving the visio link because Android Calendar drops CONFERENCE."""
    desc = _description(h.hearing_to_vevent(_visio(notes="")))
    assert f"Visioconférence: {VISIO}" in desc


@pytest.mark.parametrize("incoming, expected", [
    (f"Texte\n{BLOCK}", "Texte"),
    ("Texte\r\n" + BLOCK.replace("\n", "\r\n"), "Texte"),
    (BLOCK, ""),
    (BLOCK.replace("\n", "\r\n"), ""),
    (f"Texte\n{BLOCK}\n{BLOCK}\n{BLOCK}", "Texte"),
    (f"Texte\n{BLOCK} (bis)", f"Texte\n{BLOCK} (bis)"),
    (f"Texte {BLOCK}", f"Texte {BLOCK}"),
    ("Juge: Hon. Roy", "Juge: Hon. Roy"),
    ("", ""),
])
def test_only_the_exact_serializer_block_is_stripped(incoming, expected):
    data = {"notes": incoming}
    h.strip_dav_description_suffix(data, _visio())
    assert data["notes"] == expected


def test_no_notes_key_stays_no_notes_key():
    """Non-effacement: absent DESCRIPTION omits notes key so update_hearing preserves stored text."""
    data = {"title": "T"}
    h.strip_dav_description_suffix(data, _visio())
    assert "notes" not in data


def test_the_non_effacement_of_the_conference_link_is_untouched():
    ical = _replace_line(h.hearing_to_vevent(_visio(notes="N")),
                         "CONFERENCE", None)
    ical = _replace_line(ical, "X-PALLAS-MODALITE", None)
    data = h.vevent_to_hearing(ical)
    h.strip_dav_description_suffix(data, _visio(notes="N"))
    assert "conference_uri" not in data and "modalite" not in data
    assert data["notes"] == "N"


@pytest.mark.parametrize("notes", ["Apporter les pièces", ""])
def test_putting_back_an_unchanged_vevent_does_not_grow_the_notes(
    fake, client, notes
):
    fake.seed("hearings/h1", _visio(notes=notes, etag="e0"))
    for _ in range(3):
        _round_trip(client, "/dav/dossier-d1/h1.ics")
    stored = fake.peek("hearings/h1")
    assert stored["notes"] == notes
    assert stored["conference_uri"] == VISIO
    assert stored["modalite"] == "visioconférence"


def test_a_phone_edit_of_the_notes_keeps_the_edit_and_drops_the_block(
    fake, client
):
    fake.seed("hearings/h1", _visio(notes="Apporter les pièces", etag="e0"))
    _round_trip(client, "/dav/dossier-d1/h1.ics",
                edit=lambda b: b.replace("Apporter les pièces",
                                         "Apporter les pièces et le cahier"))
    assert fake.peek("hearings/h1")["notes"] == (
        "Apporter les pièces et le cahier")


def test_legacy_accumulated_blocks_heal_on_the_next_phone_edit(fake, client):
    fake.seed("hearings/h1",
              _visio(notes=f"Apporter les pièces\n{BLOCK}\n{BLOCK}",
                     etag="e0"))
    _round_trip(client, "/dav/dossier-d1/h1.ics")
    assert fake.peek("hearings/h1")["notes"] == "Apporter les pièces"


# ══════════════════════════════════════════════════════════════════════
# Served block preserved/stripped cleanly across client edits
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("incoming, expected", [
    (f"Texte\n{BLOCK}\nAjout du téléphone", "Texte\nAjout du téléphone"),
    ("Texte\r\n" + BLOCK.replace("\n", "\r\n") + "\r\nAjout",
     "Texte\r\nAjout"),
    (f"{BLOCK}\nAjout", "Ajout"),
    (f"Texte\n{BLOCK.replace('Hon. Roy', 'Hon. Roy (remplacé)')}\nAjout",
     f"Texte\n{BLOCK.replace('Hon. Roy', 'Hon. Roy (remplacé)')}\nAjout"),
])
def test_the_block_goes_wherever_it_stands_as_whole_lines(incoming, expected):
    data = {"notes": incoming}
    h.strip_dav_description_suffix(data, _visio())
    assert data["notes"] == expected


def test_text_typed_after_the_block_on_the_phone_never_stores_it(fake, client):
    fake.seed("hearings/h1", _visio(notes="Apporter les pièces", etag="e0"))

    def _append_on_the_phone(body: str) -> str:
        import icalendar
        cal = icalendar.Calendar.from_ical(body)
        for comp in cal.walk():
            if comp.name == "VEVENT":
                served = str(comp.get("description"))
                assert served.endswith("Juge: Hon. Roy")
                comp["description"] = icalendar.vText(
                    served + "\nApporter aussi le bordereau")
        return cal.to_ical().decode("utf-8")

    _round_trip(client, "/dav/dossier-d1/h1.ics", edit=_append_on_the_phone)
    stored = fake.peek("hearings/h1")
    assert stored["notes"] == ("Apporter les pièces\n"
                               "Apporter aussi le bordereau")
    assert "Dossier:" not in stored["notes"]


@pytest.mark.parametrize("served_from", ["d1", ""])
def test_an_event_moved_between_calendars_does_not_import_its_block(
        fake, client, served_from):
    """Calendar move re-uploading VEVENT to create branch still strips served metadata block."""
    fake.seed("dossiers/d2", {"id": "d2", "file_number": "2026-002",
                              "title": "Autre c. Autre", "status": "actif"})
    served = _visio(notes="Apporter les pièces", dossier_id=served_from,
                    dossier_file_number="2026-001" if served_from else "",
                    dossier_title="Tremblay c. Lavoie" if served_from else "")
    body = h.hearing_to_vevent(served).replace("UID:uid-h1", "UID:uid-moved")
    resp = client.put("/dav/dossier-d2/moved-1.ics", data=body.encode("utf-8"),
                      headers={**AUTH, "Content-Type": "text/calendar",
                               "If-None-Match": "*"})
    assert resp.status_code == 201, resp.get_data(as_text=True)
    stored = fake.peek("hearings/moved-1")
    assert stored["notes"] == "Apporter les pièces"
    assert stored["dossier_id"] == "d2"
    desc = _description(h.hearing_to_vevent(stored))
    assert desc.count("Type: Audience") == 1
    assert "Dossier: 2026-002 - Autre c. Autre" in desc


def test_a_phone_typed_event_keeps_every_line_of_its_text(fake, client):
    """Events without X-PALLAS properties preserve all description lines verbatim."""
    body = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//t//t//FR",
        "BEGIN:VEVENT", "UID:uid-phone", "DTSTAMP:20260920T160000Z",
        "DTSTART:20261015T130000Z", "DTEND:20261015T140000Z",
        "SUMMARY:Rendez-vous", "DESCRIPTION:Type: Rencontre\\nMa note",
        "END:VEVENT", "END:VCALENDAR", ""])
    resp = client.put("/dav/dossier-d1/phone-1.ics", data=body.encode("utf-8"),
                      headers={**AUTH, "Content-Type": "text/calendar"})
    assert resp.status_code == 201
    assert fake.peek("hearings/phone-1")["notes"] == "Type: Rencontre\nMa note"
