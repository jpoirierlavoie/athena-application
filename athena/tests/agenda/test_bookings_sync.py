"""Bookings reconciliation upsert + cron endpoint invariants.

New bookings create unconfirmed hearings without CTag bumps; confirmed bookings are never overwritten.
"""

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

from flask import Flask  # noqa: E402

with mock.patch("google.cloud.firestore.Client"):
    import routes.taches_bookings as tb
    import models.hearing as h
    from models.integrations import _seed_from_config

from config import Config  # noqa: E402

UTC = timezone.utc
UPN = "juriste@example.com"
NOW = datetime.now(UTC)
OLD = "2026-07-25T10:00:00Z"
NEW = "2026-07-25T18:00:00Z"


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(Config, "BOOKINGS_JURISTE_UPN", UPN)
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS", ("RDV",))
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_LOOKBACK_DAYS", 1)
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_LOOKAHEAD_DAYS", 90)
    monkeypatch.setattr(Config, "BOOKINGS_DEBUG_PAYLOAD", False)


class _Spy:
    def __init__(self):
        self.creates = []
        self.updates = []

    def create(self, data):
        self.creates.append(data)
        return dict(data, id="h-new"), []

    def update(self, hid, data, *, server_fields=None):
        # Spy enforces model's server-owned key check and records merged payload.
        assert h.update_key_errors(data, server_fields) == [], (
            data, server_fields,
        )
        merged = {**data, **(server_fields or {})}
        self.updates.append((hid, merged))
        return {"id": hid, **merged}, []


@pytest.fixture()
def spy(monkeypatch):
    s = _Spy()
    monkeypatch.setattr(h, "create_hearing", s.create)
    monkeypatch.setattr(h, "update_hearing", s.update)
    return s


# Bookings subject format ends with keyword: "{Client} - {Service}".
def _ev(uid="ical-1", last_mod=OLD, cancelled=False, days=3, subject="X — RDV"):
    start = NOW + timedelta(days=days)
    end = start + timedelta(hours=1)
    return {
        "id": f"EVT-{uid}", "iCalUId": uid, "subject": subject,
        "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
        "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
        "location": {"displayName": "Bureau"},
        "isOnlineMeeting": False, "onlineMeeting": {},
        "attendees": [{"emailAddress": {"address": "client@ex.com", "name": "C"}}],
        "organizer": {"emailAddress": {"address": UPN}},
        "isCancelled": cancelled, "lastModifiedDateTime": last_mod,
    }


def _stored(uid="ical-1", confirmation="à_confirmer", last_mod=OLD, days=3,
            divergence=None):
    start = NOW + timedelta(days=days)
    return {
        "id": f"h-{uid}", "source": "bookings", "graph_ical_uid": uid,
        "graph_event_id": f"EVT-{uid}", "graph_last_modified": last_mod,
        "confirmation": confirmation, "title": "RDV — X",
        "start_datetime": start, "end_datetime": start + timedelta(hours=1),
        "bookings_divergence": divergence,
    }



def _integ() -> dict:
    """Integration settings matching Config class attributes (required parameter prevents silent fallback)."""
    return _seed_from_config()

def _run(monkeypatch, reservations, existing):
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: reservations)
    monkeypatch.setattr(h, "list_bookings_all", lambda: existing)
    return tb._synchroniser(_integ(), "store")


# ── Create + idempotence ────────────────────────────────────────────────

def test_new_reservation_creates_a_confirmer(monkeypatch, spy):
    counters = _run(monkeypatch, [_ev("ical-1")], [])
    assert counters["crees"] == 1 and counters["detectes"] == 1
    assert not spy.updates
    data = spy.creates[0]
    assert data["confirmation"] == "à_confirmer"
    assert data["source"] == "bookings"
    assert data["hearing_type"] == "consultation"
    assert data["status"] == "confirmée"


def test_second_run_is_idempotent(monkeypatch, spy):
    """Lookup includes unconfirmed imports so repeated runs write nothing."""
    counters = _run(monkeypatch, [_ev("ical-1", last_mod=OLD)],
                    [_stored("ical-1", last_mod=OLD)])
    assert not spy.creates and not spy.updates
    assert counters == {"vus": 1, "detectes": 1, "crees": 0,
                        "modifies": 0, "annules": 0, "divergences": 0,
                        "annulations_desarmees": False}


def test_sync_lookup_uses_list_bookings_all(monkeypatch, spy):
    """Sync lookup uses list_bookings_all (includes refusée) so refused bookings are not re-imported."""
    called = {"all": 0}
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [])
    monkeypatch.setattr(h, "list_bookings_all",
                        lambda: called.__setitem__("all", called["all"] + 1) or [])

    def _forbidden(**k):
        raise AssertionError("sync must not call list_hearings for its lookup")

    monkeypatch.setattr(h, "list_hearings", _forbidden)
    tb._synchroniser(_integ(), "store")
    assert called["all"] == 1


def test_refused_booking_not_resurrected(monkeypatch, spy):
    counters = _run(monkeypatch, [_ev("ical-1", last_mod=NEW)],
                    [_stored("ical-1", confirmation="refusée", last_mod=OLD)])
    assert not spy.creates and not spy.updates
    assert counters["crees"] == 0 and counters["detectes"] == 1


# ── Modified ──────────────────────────────────────────────────────────────

def test_modified_pending_updates_silently(monkeypatch, spy):
    counters = _run(monkeypatch, [_ev("ical-1", last_mod=NEW)],
                    [_stored("ical-1", confirmation="à_confirmer", last_mod=OLD)])
    assert counters["modifies"] == 1 and counters["divergences"] == 0
    hid, data = spy.updates[0]
    assert hid == "h-ical-1"
    assert data["graph_last_modified"] == NEW
    assert "bookings_divergence" not in data


def test_modified_confirmed_records_divergence_without_overwrite(monkeypatch, spy):
    ev = _ev("ical-1", last_mod=NEW, days=5)
    counters = _run(monkeypatch, [ev],
                    [_stored("ical-1", confirmation="", last_mod=OLD, days=3)])
    assert counters["divergences"] == 1 and counters["modifies"] == 0
    hid, data = spy.updates[0]
    div = data["bookings_divergence"]
    assert div["motif"] == "modifié_côté_client" and div["vu"] is False
    assert div["nouveau_debut"]
    assert "start_datetime" not in data and "end_datetime" not in data


# ── CTag bump on confirmed imports ──────────────────────────────────────


@pytest.fixture()
def bumps(monkeypatch):
    names = []
    monkeypatch.setattr(tb, "bump_ctag", lambda name: names.append(name))
    return names


@pytest.mark.parametrize("days, dossier_id, expected", [
    (5, "", "general"),
    (3, "", "general"),
    (5, "d1", "dossier:d1"),
])
def test_a_write_to_a_confirmed_import_bumps_its_collection(
        monkeypatch, spy, bumps, days, dossier_id, expected):
    """Bookkeeping updates on confirmed imports regenerate etag so DavX5 stays in sync."""
    stored = {**_stored("ical-1", confirmation="", last_mod=OLD, days=3),
              "dossier_id": dossier_id}
    _run(monkeypatch, [_ev("ical-1", last_mod=NEW, days=days)], [stored])
    assert len(spy.updates) == 1
    assert bumps == [expected]


def test_a_confirmed_import_cancelled_client_side_bumps(monkeypatch, spy, bumps):
    _run(monkeypatch, [_ev("ical-1", cancelled=True)],
         [_stored("ical-1", confirmation="")])
    assert spy.updates[0][1]["bookings_divergence"]["motif"] == "annulé_côté_client"
    assert bumps == ["general"]


@pytest.mark.parametrize("reservations, confirmation", [
    ([_ev("ical-1", last_mod=NEW)], "à_confirmer"),
    ([_ev("ical-1", cancelled=True)], "à_confirmer"),
    ([], "à_confirmer"),
])
def test_a_write_to_a_pending_import_never_bumps(
        monkeypatch, spy, bumps, reservations, confirmation):
    _run(monkeypatch, reservations,
         [_stored("ical-1", confirmation=confirmation, days=3)])
    assert spy.updates and bumps == []


def test_a_refused_write_never_bumps(monkeypatch, bumps):
    monkeypatch.setattr(h, "update_hearing",
                        lambda hid, data, *, server_fields=None: (None, ["refus"]))
    _run(monkeypatch, [_ev("ical-1", last_mod=NEW, days=5)],
         [_stored("ical-1", confirmation="", last_mod=OLD, days=3)])
    assert bumps == []


def test_a_bump_failure_after_the_write_is_logged_never_raised(
        monkeypatch, spy, caplog):
    def _down(name):
        raise RuntimeError("dav_sync unavailable")
    monkeypatch.setattr(tb, "bump_ctag", _down)
    counters = _run(monkeypatch, [_ev("ical-1", last_mod=NEW, days=5)],
                    [_stored("ical-1", confirmation="", last_mod=OLD, days=3)])
    assert counters["divergences"] == 1
    assert any("DAV bump failed" in r.getMessage() for r in caplog.records)


# ── Cancelled ─────────────────────────────────────────────────────────────

def test_cancelled_flag_pending_becomes_annule_client(monkeypatch, spy):
    counters = _run(monkeypatch, [_ev("ical-1", cancelled=True)],
                    [_stored("ical-1", confirmation="à_confirmer")])
    assert counters["annules"] == 1
    _hid, data = spy.updates[0]
    assert data == {"confirmation": "annulée_client"}


def test_cancelled_confirmed_records_divergence(monkeypatch, spy):
    counters = _run(monkeypatch, [_ev("ical-1", cancelled=True)],
                    [_stored("ical-1", confirmation="")])
    assert counters["annules"] == 1
    _hid, data = spy.updates[0]
    assert data["bookings_divergence"]["motif"] == "annulé_côté_client"
    assert "confirmation" not in data


def test_absence_in_window_cancels(monkeypatch, spy):
    counters = _run(monkeypatch, [], [_stored("gone", confirmation="à_confirmer",
                                              days=3)])
    assert counters["annules"] == 1
    _hid, data = spy.updates[0]
    assert data == {"confirmation": "annulée_client"}


def test_absence_out_of_window_left_alone(monkeypatch, spy):
    _run(monkeypatch, [], [_stored("far", confirmation="à_confirmer", days=200)])
    assert not spy.updates


def test_absence_loop_is_DISARMED_when_the_settings_are_a_fallback(
    monkeypatch, spy, caplog
):
    """Fallback settings disarm absence cancellations while keeping creation armed."""
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [])
    monkeypatch.setattr(
        h, "list_bookings_all",
        lambda: [_stored("gone", confirmation="à_confirmer", days=3)],
    )
    with caplog.at_level("WARNING"):
        counters = tb._synchroniser(_integ(), "unreadable")

    assert not spy.updates, "une réservation réelle a été annulée à tort"
    assert counters["annules"] == 0
    assert counters["annulations_desarmees"] is True
    raisons = [
        getattr(r, "json_fields", {}).get("reason")
        for r in caplog.records if r.name == "pallas.bookings"
    ]
    assert "reglages_replies" in raisons


def test_absence_loop_STAYS_ARMED_on_a_fresh_deploy(monkeypatch, spy):
    """Unset stored settings (fresh deploy) keep absence cancellation armed."""
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [])
    monkeypatch.setattr(
        h, "list_bookings_all",
        lambda: [_stored("gone", confirmation="à_confirmer", days=3)],
    )
    counters = tb._synchroniser(_integ(), "absent")
    assert counters["annules"] == 1
    assert counters["annulations_desarmees"] is False


def test_the_SAME_keyword_object_reaches_both_readers(monkeypatch):
    """Predicate and extractor share the same keyword object to avoid silent type drift."""
    vus: list = []
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [_ev("ical-1")])
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    vrai_est = tb.graph_calendrier.est_reservation
    vrai_extr = tb.graph_calendrier.extraire

    def _est(ev, *, mots_cles=None):
        vus.append(("est", mots_cles))
        return vrai_est(ev, mots_cles=mots_cles)

    def _extr(ev, *, mots_cles=None):
        vus.append(("extr", mots_cles))
        return vrai_extr(ev, mots_cles=mots_cles)

    monkeypatch.setattr(tb.graph_calendrier, "est_reservation", _est)
    monkeypatch.setattr(tb.graph_calendrier, "extraire", _extr)
    tb._synchroniser(_integ(), "store")

    passes = [m for _n, m in vus]
    assert len(passes) >= 2
    premier = passes[0]
    for autre in passes[1:]:
        assert autre is premier, "deux jeux de mots-clés distincts sur un cycle"


def test_already_flagged_confirmed_cancel_is_idempotent(monkeypatch, spy):
    div = {"motif": "annulé_côté_client", "detail": "x", "vu": False}
    _run(monkeypatch, [], [_stored("c", confirmation="", days=3, divergence=div)])
    assert not spy.updates


# ── Cron endpoint guards ──────────────────────────────────────────────────

@pytest.fixture()
def client():
    app = Flask(__name__)
    app.register_blueprint(tb.taches_bookings_bp)
    return app.test_client()


def test_sync_forbidden_without_cron_header(client):
    assert client.get("/taches/bookings/sync").status_code == 403


def test_sync_short_circuits_when_inactive(client, monkeypatch):
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_ACTIVE", False)
    r = client.get("/taches/bookings/sync", headers={"X-Appengine-Cron": "true"})
    assert r.status_code == 200 and r.get_json() == {"actif": False}


def test_sync_short_circuits_when_not_configured(client, monkeypatch):
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_ACTIVE", True)
    monkeypatch.setattr(Config, "GRAPH_TENANT_ID", "")
    r = client.get("/taches/bookings/sync", headers={"X-Appengine-Cron": "true"})
    assert r.status_code == 200 and r.get_json()["configure"] is False


def test_sync_runs_and_returns_counters(client, monkeypatch, spy):
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_ACTIVE", True)
    for k, v in [("GRAPH_TENANT_ID", "t"), ("GRAPH_CLIENT_ID", "c"),
                 ("GRAPH_CLIENT_SECRET", "s"), ("GRAPH_SENDER_UPN", "r@x")]:
        monkeypatch.setattr(Config, k, v)
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [_ev("ical-1")])
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    r = client.get("/taches/bookings/sync", headers={"X-Appengine-Cron": "true"})
    body = r.get_json()
    assert r.status_code == 200 and body["actif"] is True and body["crees"] == 1


def test_an_unreadable_lookup_aborts_the_cycle_before_any_write(
    client, monkeypatch, spy
):
    """Unreadable lookup aborts the sync cycle with no writes instead of duplicating bookings."""
    monkeypatch.setattr(Config, "BOOKINGS_SYNC_ACTIVE", True)
    for k, v in [("GRAPH_TENANT_ID", "t"), ("GRAPH_CLIENT_ID", "c"),
                 ("GRAPH_CLIENT_SECRET", "s"), ("GRAPH_SENDER_UPN", "r@x")]:
        monkeypatch.setattr(Config, k, v)
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [_ev("ical-1")])

    def _down():
        raise RuntimeError("firestore down")

    monkeypatch.setattr(h, "list_bookings_all", _down)
    events = []
    monkeypatch.setattr(tb, "log_bookings_event",
                        lambda event, outcome="success", **kw:
                        events.append((event, outcome, kw.get("reason"))))
    r = client.get("/taches/bookings/sync", headers={"X-Appengine-Cron": "true"})
    assert r.status_code == 200 and r.get_json()["erreur"] == "firestore"
    assert spy.creates == [] and spy.updates == []
    assert events == [("bookings_sync_erreur_graph", "failure",
                       "lecture_firestore")]


def test_the_lookup_reader_propagates(monkeypatch):
    from tests._fake_firestore import install
    from google.api_core import exceptions as gexc
    fake = install(monkeypatch, h)
    server = fake._fake_server

    def failing(request, metadata=None, **kwargs):
        raise gexc.ServiceUnavailable("injected query failure")

    monkeypatch.setattr(server, "run_query", failing)
    with pytest.raises(gexc.ServiceUnavailable):
        h.list_bookings_all()


def test_debug_payload_never_logs_the_subject(monkeypatch, caplog):
    """Debug log omits meeting subject (client PII), logging booleans and domains only."""
    import logging as _logging
    monkeypatch.setattr(Config, "BOOKINGS_JURISTE_UPN", UPN)
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS", ("RDV",))
    ev = _ev("ical-1", subject="RDV — Consultation Marie Tremblay")
    with caplog.at_level(_logging.DEBUG, logger=tb.logger.name):
        tb._debug_payload([ev], Config.BOOKINGS_SUBJECT_KEYWORDS)
    text = caplog.text
    assert "Marie Tremblay" not in text and "Consultation" not in text
    assert "keyword_match" in text and "organizer_match" in text


# ── Derived hearing type from Bookings service ──────────────────────────


def test_le_type_est_derive_du_mot_cle(client, monkeypatch, spy):
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS",
                        ("Consultation", "Rencontre"))
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    monkeypatch.setattr(
        tb.graph_calendrier, "lister_reservations",
        lambda debut, fin: [_ev("ical-c", subject="Jean - Consultation"),
                            _ev("ical-r", subject="Jean - Rencontre")],
    )
    tb._synchroniser(_integ(), "store")
    types = sorted(d["hearing_type"] for d in spy.creates)
    assert types == ["consultation", "rencontre"]


def test_un_mot_cle_non_mappe_retombe_sur_le_defaut_en_le_disant(
    client, monkeypatch, spy, caplog
):
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS", ("Médiation",))
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    monkeypatch.setattr(
        tb.graph_calendrier, "lister_reservations",
        lambda debut, fin: [_ev("ical-m", subject="Jean - Médiation")],
    )
    with caplog.at_level("WARNING"):
        tb._synchroniser(_integ(), "store")
    assert spy.creates[0]["hearing_type"] == Config.BOOKINGS_TYPE_DEFAUT
    champs = [
        getattr(r, "json_fields", {}) for r in caplog.records
        if getattr(r, "json_fields", {}).get("event")
        == "bookings_mot_cle_non_mappe"
    ]
    assert champs, "aucun événement typé émis"
    assert champs[0]["mot_cle"] == "Médiation"
    assert champs[0]["type_defaut"] == Config.BOOKINGS_TYPE_DEFAUT
    assert not any("Jean" in (r.getMessage() or "") for r in caplog.records)


def test_les_deux_types_restent_extrajudiciaires():
    """Derived booking types stay extrajudiciaire so forum_of and _validate accept them."""
    for t in Config.BOOKINGS_TYPE_PAR_MOT_CLE.values():
        assert t in h.VALID_HEARING_TYPES
        assert h.forum_of(t) == "extrajudiciaire"


def test_un_titre_interne_n_est_plus_importe(client, monkeypatch, spy):
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS", ("Réunion",))
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    monkeypatch.setattr(
        tb.graph_calendrier, "lister_reservations",
        lambda debut, fin: [_ev("ical-x", subject="Réunion d'équipe")],
    )
    counters = tb._synchroniser(_integ(), "store")
    assert counters["detectes"] == 0 and counters["crees"] == 0
    assert spy.creates == []


def test_aucun_mot_cle_est_signale_fort_et_ne_synchronise_rien(
    client, monkeypatch
):
    """Empty keywords abort sync so the absence loop cannot falsely cancel existing imports."""
    monkeypatch.setattr(Config, "BOOKINGS_SUBJECT_KEYWORDS", ())
    appele = []
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda *a, **k: appele.append(1) or [])
    r = client.get("/taches/bookings/sync", headers={"X-Appengine-Cron": "true"})
    assert r.status_code == 200
    assert r.get_json()["mots_cles"] == 0
    assert appele == []


def test_evenement_miroir_ni_cree_ni_detecte(monkeypatch, spy):
    """Outlook mirror marker prevents re-importing Athena's own mirrored hearings."""
    from utils import graph_calendrier as gc
    ev = _ev("ical-m")
    ev["singleValueExtendedProperties"] = [
        {"id": gc.MIROIR_PROP_ID, "value": "h-42|etag-1"}
    ]
    counters = _run(monkeypatch, [ev], [])
    assert counters["detectes"] == 0 and counters["crees"] == 0
    assert spy.creates == [] and spy.updates == []


def test_un_refus_du_modele_est_journalise(client, monkeypatch, caplog):
    monkeypatch.setattr(h, "list_bookings_all", lambda: [])
    monkeypatch.setattr(h, "create_hearing", lambda d: (None, ["Titre requis."]))
    monkeypatch.setattr(tb.graph_calendrier, "lister_reservations",
                        lambda debut, fin: [_ev("ical-1")])
    with caplog.at_level("WARNING"):
        counters = tb._synchroniser(_integ(), "store")
    assert counters["detectes"] == 1 and counters["crees"] == 0
    assert any("cr\u00e9ation refus\u00e9e" in r.message for r in caplog.records)
