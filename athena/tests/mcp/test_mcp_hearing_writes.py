"""Hearing and Bookings tools (update_hearing, create_hearing_series, decide_rendez_vous): DST preservation, Bookings locks, and Graph cancellation."""

import ast
import os
import pathlib
import sys
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import pytest
from google.api_core import exceptions as gexc

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import dav.sync as dav_sync
    import mcp.handlers as handlers
    import mcp.tools as tools
    import mcp.write_support as write_support
    from models import hearing as hearing_model
    from models import partie as partie_model
    from services import rendez_vous

from tests._fake_firestore import install  # noqa: E402
from tz import mtl_to_utc  # noqa: E402
from utils import recurrence  # noqa: E402
from utils.graph import GraphError  # noqa: E402

# Imported before install() so the sys.modules sweep patches their db.
_ = (dav_sync, partie_model, write_support)

UTC = timezone.utc
WHEN = datetime(2026, 9, 1, tzinfo=UTC)


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n in ("dav.sync", "mcp.write_support"))
            and getattr(m, "db", None) is not None]


@pytest.fixture
def fake(monkeypatch):
    fake = install(monkeypatch, *_fake_modules())
    for did, num, status in (("d1", "2026-001", "actif"),
                             ("d2", "2026-002", "actif"),
                             ("d3", "2026-003", "fermé")):
        fake.seed(f"dossiers/{did}", {"id": did, "file_number": num,
                                      "title": f"Dossier {num}",
                                      "status": status})
        fake.seed(f"dav_sync/dossier:{did}", {"ctag": "c0", "sync_token": "c0",
                                             "updated_at": WHEN})
    fake.seed("dav_sync/general", {"ctag": "g0", "sync_token": "g0",
                                   "updated_at": WHEN})
    # Series occurrences and future 'terminée' checks use a frozen day.
    monkeypatch.setattr(handlers.deadlines, "today_mtl",
                        lambda: date(2026, 10, 1))
    return fake


@pytest.fixture
def graph(monkeypatch):
    """Graph configured; every cancellation recorded as (event id, text)."""
    calls = []
    monkeypatch.setattr(rendez_vous.Config, "bookings_configured", lambda: True)
    monkeypatch.setattr(
        rendez_vous.graph_calendrier, "annuler_reservation",
        lambda gid, motif="": calls.append((gid, motif)),
    )
    return calls


def _mtl(y, m, d, hh=0, mm=0) -> datetime:
    return mtl_to_utc(datetime(y, m, d, hh, mm))


def _dt(value) -> datetime:
    return datetime.fromtimestamp(value.timestamp(), tz=UTC)


def _hearing(fake, hid="h1", *, start=None, end=None, **over) -> dict:
    start = start or _mtl(2026, 10, 15, 9)
    end = end or start + timedelta(hours=1)
    doc = {
        "id": hid, "title": "Rencontre", "hearing_type": "rencontre",
        "dossier_id": "d1", "dossier_file_number": "2026-001",
        "dossier_title": "Dossier 2026-001",
        "start_datetime": start, "end_datetime": end, "all_day": False,
        "location": "", "court": "", "judge": "", "notes": "Notes initiales.",
        "reminder_minutes": 1440, "status": "confirmée",
        "modalite": "présentiel", "conference_uri": "",
        "source": "", "confirmation": "", "serie_id": "", "serie_rule": None,
        "vevent_uid": f"uid-{hid}", "dav_href": f"/dav/dossier-d1/{hid}.ics",
        "etag": f"e-{hid}", "created_at": WHEN, "updated_at": WHEN,
    }
    doc.update(over)
    fake.seed(f"hearings/{hid}", doc)
    return doc


def _booking(fake, hid="b1", *, confirmation="à_confirmer", **over) -> dict:
    return _hearing(
        fake, hid, title="Consultation", hearing_type="consultation",
        dossier_id="", dossier_file_number="", dossier_title="",
        dav_href=f"/dav/general/{hid}.ics", source="bookings",
        confirmation=confirmation, graph_event_id=f"EVT-{hid}",
        graph_ical_uid=f"UID-{hid}", client_email="client@ex.com",
        client_nom="Jean Tremblay", **over)


def _partie(fake, pid="p1", email="client@ex.com"):
    fake.seed(f"parties/{pid}", {
        "id": pid, "type": "individual", "contact_role": "client",
        "first_name": "Jean", "last_name": "Tremblay", "email": email,
        "updated_at": WHEN, "etag": f"e-{pid}"})


def _stored(fake, hid="h1") -> dict:
    return fake.peek(f"hearings/{hid}")


def _ctag(fake, did="d1") -> str:
    name = f"dossier:{did}" if did else "general"
    return fake.peek(f"dav_sync/{name}")["ctag"]


def _hearing_commits(fake, hid="h1") -> list:
    return [c for c in fake.commits
            if any(p == f"hearings/{hid}" for _k, p in c.ops)]


def _refused(call, *args, match=None) -> tools.ToolArgumentError:
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        call(*args)
    if match is not None:
        assert match in str(excinfo.value), str(excinfo.value)
    return excinfo.value


def _fail_hearing_commits(fake) -> list:
    failed = []

    def hook(info):
        if any(p.startswith("hearings/") for _, p in info.ops):
            failed.append(1)
            raise gexc.ServiceUnavailable("injected commit failure")

    fake.add_commit_hook(hook)
    return failed


def _fail_queries_on(monkeypatch, fake, collection: str) -> None:
    server = fake._fake_server
    real = server.run_query

    def failing(request, metadata=None, **kwargs):
        sq = request["structured_query"]._pb
        if sq.from_ and sq.from_[0].collection_id == collection:
            raise gexc.ServiceUnavailable("injected query failure")
        return real(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "run_query", failing)


def test_the_calendar_vocabularies_are_the_models():
    assert tools._HEARING_MODALITES == list(hearing_model.VALID_MODALITES)
    assert tools._HEARING_STATUSES == list(hearing_model.VALID_STATUSES)
    assert tools._HEARING_REMINDERS == list(hearing_model.VALID_REMINDER_MINUTES)
    assert set(tools._HEARING_CREATE_STATUSES) < set(hearing_model.VALID_STATUSES)
    assert tools._SERIES_FREQUENCIES == list(recurrence.VALID_FREQUENCIES)
    assert tools._SERIES_MAX == recurrence.MAX_SERIE_OCCURRENCES
    props = {n: tools.TOOLS[n]["input_schema"]["properties"]
             for n in ("create_hearing", "create_hearing_series",
                       "update_hearing")}
    for name, p in props.items():
        assert p["modalite"]["enum"] == tools._HEARING_MODALITES, name
        assert p["reminder_minutes"]["enum"] == tools._HEARING_REMINDERS, name
    assert props["update_hearing"]["status"]["enum"] == tools._HEARING_STATUSES
    assert props["create_hearing"]["status"]["enum"] == ["à_confirmer",
                                                          "confirmée"]
    series = props["create_hearing_series"]
    assert series["count"]["maximum"] == recurrence.MAX_SERIE_OCCURRENCES
    assert series["frequency"]["enum"] == list(recurrence.VALID_FREQUENCIES)


def test_the_policies_are_the_plans():
    assert tools.idempotency_policy("create_hearing_series") == "required"
    assert tools.idempotency_policy("decide_rendez_vous") == "required"
    assert tools.idempotency_policy("update_hearing") == "optional"
    assert tools.TOOLS["decide_rendez_vous"]["concurrency"] == "required"
    assert tools.TOOLS["update_hearing"]["concurrency"] == "optional"
    assert {"update_hearing", "decide_rendez_vous"} <= tools.EDIT_TOOLS
    assert "create_hearing_series" not in tools.EDIT_TOOLS
    assert tools.OUTBOUND_TOOLS == frozenset({"decide_rendez_vous"})


def test_a_new_day_keeps_the_montreal_hour_and_the_duration_across_dst(fake):
    """Rescheduling across DST preserves Montréal wall-clock time and duration (14:00Z, not UTC timedelta)."""
    _hearing(fake, start=_mtl(2026, 10, 30, 9), end=_mtl(2026, 10, 30, 10, 30))
    fake.reset_logs()
    before = _ctag(fake)

    payload = handlers.update_hearing({"hearing_id": "h1",
                                       "date": "2026-11-06"})

    stored = _stored(fake)
    assert _dt(stored["start_datetime"]) == datetime(2026, 11, 6, 14, tzinfo=UTC)
    assert _dt(stored["end_datetime"]) == datetime(2026, 11, 6, 15, 30, tzinfo=UTC)
    assert stored["updated_via"] == "mcp" and stored["etag"] != "e-h1"
    assert payload["entity"]["date"] == "2026-11-06T09:00:00-05:00"
    assert payload["entity"]["end"] == "2026-11-06T10:30:00-05:00"
    assert payload["entity"]["etag"] == stored["etag"]
    assert set(payload["changed_fields"]) == {"start_datetime", "end_datetime"}
    assert payload["outlook_mirror"] == "follows"
    assert payload["ctag_bumped"] is True and _ctag(fake) != before
    (commit,) = _hearing_commits(fake)
    assert commit.transaction is not None


def test_a_new_start_hour_keeps_the_duration(fake):
    _hearing(fake)
    handlers.update_hearing({"hearing_id": "h1", "start_time": "14:00"})
    stored = _stored(fake)
    assert _dt(stored["start_datetime"]) == _mtl(2026, 10, 15, 14)
    assert _dt(stored["end_datetime"]) == _mtl(2026, 10, 15, 15)


def test_an_end_hour_alone_moves_only_the_end_and_is_refused_before_the_start(
    fake,
):
    _hearing(fake)
    handlers.update_hearing({"hearing_id": "h1", "end_time": "11:30"})
    stored = _stored(fake)
    assert _dt(stored["start_datetime"]) == _mtl(2026, 10, 15, 9)
    assert _dt(stored["end_datetime"]) == _mtl(2026, 10, 15, 11, 30)

    before = _stored(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "end_time": "08:00"}, match="end_time")
    assert _stored(fake) == before


def test_all_day_and_timed_flips(fake):
    _hearing(fake)
    handlers.update_hearing({"hearing_id": "h1", "all_day": True})
    stored = _stored(fake)
    assert stored["all_day"] is True
    assert _dt(stored["start_datetime"]) == datetime(2026, 10, 15, tzinfo=UTC)

    before = _stored(fake)
    _refused(handlers.update_hearing, {"hearing_id": "h1", "all_day": False},
             match="start_time")
    assert _stored(fake) == before
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "all_day": True, "start_time": "09:00"},
             match="all_day")

    handlers.update_hearing({"hearing_id": "h1", "start_time": "10:00"})
    stored = _stored(fake)
    assert stored["all_day"] is False
    assert _dt(stored["start_datetime"]) == _mtl(2026, 10, 15, 10)
    assert _dt(stored["end_datetime"]) == _mtl(2026, 10, 15, 11)


def test_values_already_stored_write_nothing(fake):
    _hearing(fake)
    fake.reset_logs()
    before = _ctag(fake)
    payload = handlers.update_hearing(
        {"hearing_id": "h1", "title": "Rencontre", "start_time": "09:00"})
    assert payload["changed_fields"] == []
    assert payload["outlook_mirror"] == "unchanged"
    assert payload["ctag_bumped"] is False and _ctag(fake) == before
    assert _hearing_commits(fake) == []
    assert any("rien n'a été modifié" in w for w in payload["warnings"])


def test_a_stale_etag_writes_nothing(fake):
    _hearing(fake)
    before = _stored(fake)
    err = _refused(handlers.update_hearing,
                   {"hearing_id": "h1", "title": "X", "expected_etag": "vieux"})
    assert err.reason == "stale_etag"
    assert "list_hearings" in str(err) and "get_agenda" in str(err)
    assert _stored(fake) == before


def test_an_unknown_event_and_an_unreadable_one_are_told_apart(
    fake, monkeypatch,
):
    _refused(handlers.update_hearing, {"hearing_id": "absent", "title": "X"},
             match="introuvable")

    def broken(_hid):
        raise gexc.ServiceUnavailable("blip")

    monkeypatch.setattr(hearing_model, "get_hearing_strict", broken)
    err = _refused(handlers.update_hearing, {"hearing_id": "h1", "title": "X"})
    assert "Lecture" in str(err) and "introuvable" not in str(err)


@pytest.mark.parametrize("confirmation", ["à_confirmer", "annulée_client",
                                          "refusée"])
def test_an_undecided_or_refused_booking_is_never_edited(fake, confirmation):
    _booking(fake, confirmation=confirmation)
    before = _stored(fake, "b1")
    err = _refused(handlers.update_hearing,
                   {"hearing_id": "b1", "title": "Détour"})
    if confirmation == "refusée":
        assert "refusée" in str(err)
    else:
        assert "decide_rendez_vous" in str(err)
    assert _stored(fake, "b1") == before


# Confirmed Bookings meetings only allow dossier/notes edits; lock table stays aligned with schema.
_LOCKED_ON_A_BOOKING = [
    ("title", "Autre titre"),
    ("hearing_type", "audience"),
    ("date", "2026-10-20"),
    ("start_time", "15:00"),
    ("end_time", "11:00"),
    ("all_day", True),
    ("location", "Bureau"),
    ("court", "Cour supérieure"),
    ("judge", "Juge Untel"),
    ("modalite", "visioconférence"),
    ("conference_uri", "https://ex.com/v"),
    ("reminder_minutes", 60),
    ("status", "annulée"),
    ("status", "reportée"),
]
_LOCKED_IDS = [f"{k}={v}" for k, v in _LOCKED_ON_A_BOOKING]


def test_the_locked_table_covers_every_edit_argument_but_dossier_and_notes():
    locked = {key for key, _value in _LOCKED_ON_A_BOOKING}
    edit_args = set(handlers._HEARING_EDIT_KEYS) - {"detach_from_series"}
    assert locked | handlers._BOOKINGS_OPEN_ARGS == edit_args
    assert handlers._BOOKINGS_OPEN_ARGS == {"dossier_id", "notes",
                                            "notes_append"}


@pytest.mark.parametrize("key,value", _LOCKED_ON_A_BOOKING, ids=_LOCKED_IDS)
def test_a_confirmed_booking_refuses_every_change_but_dossier_and_notes(
    fake, key, value,
):
    _booking(fake, confirmation="")
    before, ctag = _stored(fake, "b1"), _ctag(fake, "")
    err = _refused(handlers.update_hearing, {"hearing_id": "b1", key: value})
    message = str(err)
    assert f"`{key}` refusé :" in message
    assert "Outlook" in message and "Bookings" in message
    assert "dossier_id" in message and "notes_append" in message
    assert "Rien n'a été modifié" in message
    assert err.reason == tools.DEFAULT_REFUSAL_REASON
    assert _stored(fake, "b1") == before
    assert _hearing_commits(fake, "b1") == []
    assert _ctag(fake, "") == ctag


# Fields absent from Outlook or ignored by sync route to the web app, not Outlook.
_NOT_CARRIED_BACK_FROM_OUTLOOK = [
    ("hearing_type", "audience"), ("reminder_minutes", 60),
    ("court", "Cour supérieure"), ("judge", "Juge Untel"),
    ("title", "Autre titre"), ("location", "Bureau"),
]


@pytest.mark.parametrize("key,value", _NOT_CARRIED_BACK_FROM_OUTLOOK,
                         ids=[k for k, _v in _NOT_CARRIED_BACK_FROM_OUTLOOK])
def test_the_refusal_sends_each_change_where_it_can_be_made(fake, key, value):
    """Confirmed Bookings refusals send reschedule/cancel to Outlook and all other edits to the web app."""
    _booking(fake, confirmation="")
    message = str(_refused(handlers.update_hearing,
                           {"hearing_id": "b1", key: value}))
    assert "Pour le reporter ou l'annuler, faites-le dans Outlook" in message
    assert "Tout autre changement se fait dans l'application" in message
    assert "en changer autre chose, faites-le dans Outlook" not in message


def test_the_refusal_names_every_locked_argument_and_writes_nothing(fake):
    _booking(fake, confirmation="")
    before = _stored(fake, "b1")
    err = _refused(handlers.update_hearing, {
        "hearing_id": "b1", "dossier_id": "d1", "date": "2026-10-20",
        "start_time": "15:00", "location": "Bureau",
        "notes_append": "Apporter le bail."})
    message = str(err)
    assert message.startswith("`date`, `start_time`, `location` refusés :")
    assert _stored(fake, "b1") == before


def test_a_confirmed_booking_moves_to_its_dossier(fake):
    """Moving a confirmed Bookings event to a dossier triggers DAV relocation without an Outlook warning."""
    _booking(fake, confirmation="")
    old, new = _ctag(fake, ""), _ctag(fake, "d1")
    payload = handlers.update_hearing({"hearing_id": "b1", "dossier_id": "d1"})
    stored = _stored(fake, "b1")
    assert stored["dossier_id"] == "d1"
    assert stored["dossier_file_number"] == "2026-001"
    assert stored["dossier_title"] == "Dossier 2026-001"
    assert _dt(stored["start_datetime"]) == _mtl(2026, 10, 15, 9)
    assert stored["source"] == "bookings" and stored["confirmation"] == ""
    assert stored["graph_event_id"] == "EVT-b1"
    assert payload["moved"] is True
    assert payload["changed_fields"] == ["dossier_id"]
    assert payload["outlook_mirror"] == "not_mirrored"
    assert not [w for w in payload["warnings"] if "Outlook" in w]
    assert fake.peek("dav_sync/general/tombstones/b1") is not None
    assert _ctag(fake, "") != old and _ctag(fake, "d1") != new


def test_a_confirmed_booking_takes_notes_replaced_or_appended(fake):
    _booking(fake, confirmation="")
    replaced = handlers.update_hearing({"hearing_id": "b1",
                                        "notes": "Client anxieux."})
    assert _stored(fake, "b1")["notes"] == "Client anxieux."
    assert replaced["changed_fields"] == ["notes"]
    assert replaced["outlook_mirror"] == "not_mirrored"
    handlers.update_hearing({"hearing_id": "b1",
                             "notes_append": "Apporter le bail."})
    notes = _stored(fake, "b1")["notes"]
    assert notes.startswith("Client anxieux.") and "Apporter le bail." in notes


def test_a_value_already_stored_is_no_change_and_is_not_refused(fake):
    _booking(fake, confirmation="")
    payload = handlers.update_hearing({
        "hearing_id": "b1", "title": "Consultation", "status": "confirmée",
        "date": "2026-10-15", "start_time": "09:00",
        "notes_append": "Rappeler vendredi."})
    assert payload["changed_fields"] == ["notes"]
    assert _stored(fake, "b1")["title"] == "Consultation"
    noop = handlers.update_hearing({"hearing_id": "b1",
                                    "title": "Consultation"})
    assert noop["changed_fields"] == [] and noop["ctag_bumped"] is False


def test_a_resent_modality_on_a_booking_carries_no_outlook_sentence(fake):
    """Re-sending stored modality/link on a Bookings event emits no Outlook transmission warning."""
    _booking(fake, confirmation="", modalite="présentiel",
             conference_uri="https://ex.com/teams")
    payload = handlers.update_hearing({
        "hearing_id": "b1", "modalite": "présentiel",
        "notes_append": "Salle 2.08."})
    assert payload["changed_fields"] == ["notes"]
    assert not [w for w in payload["warnings"] if "Outlook" in w]

    _hearing(fake, "h2", conference_uri="https://ex.com/v")
    internal = handlers.update_hearing({
        "hearing_id": "h2", "modalite": "présentiel",
        "notes_append": "Salle 2.08."})
    assert any("visioconférence" in w for w in internal["warnings"])


@pytest.mark.parametrize("key,value", _LOCKED_ON_A_BOOKING, ids=_LOCKED_IDS)
def test_an_internal_event_is_unaffected_by_the_bookings_lock(
    fake, key, value,
):
    _hearing(fake)
    payload = handlers.update_hearing({"hearing_id": "h1", key: value})
    assert payload["changed_fields"], key
    assert _hearing_commits(fake, "h1")
    assert payload["outlook_mirror"] in ("follows", "removed")


def test_every_surface_states_the_d10_lock():
    from mcp import disclosure

    desc = tools.TOOLS["update_hearing"]["description"]
    assert "seuls `dossier_id`, `notes`, `notes_append` sont admis ici" in desc
    assert "seul ce connecteur est restreint" in desc
    assert "reporter ou annuler se fait dans Outlook" in desc
    assert "toute autre modification à l'application" in desc
    assert "Outlook" in tools.TOOLS["decide_rendez_vous"]["description"]
    text = disclosure.build_instructions(tools.TOOLS)
    assert ("un rendez-vous CONFIRMÉ ne se reporte ni ne s'annule ici "
            "(Outlook)") in text
    assert "Un rendez-vous déjà CONFIRMÉ n'est pas refusé ici" in (
        tools.TOOLS["decide_rendez_vous"]["description"])
    assert not hasattr(handlers, "_BOOKINGS_NOT_UPDATED")
    assert not hasattr(handlers, "_BOOKINGS_UNCANCELLED")


def test_an_unseen_bookings_divergence_is_said_never_blocked(fake):
    """Unseen Bookings slot divergence warns to check Réception without blocking notes or blaming the client."""
    _booking(fake, confirmation="", bookings_divergence={
        "motif": "modifie", "detail": "", "vu": False})
    payload = handlers.update_hearing({"hearing_id": "b1",
                                       "notes_append": "Rappeler."})
    assert "Rappeler." in _stored(fake, "b1")["notes"]
    assert handlers._BOOKINGS_DIVERGENCE_UNSEEN in payload["warnings"]
    assert "Le client a déplacé" not in handlers._BOOKINGS_DIVERGENCE_UNSEEN
    assert "Réception" in handlers._BOOKINGS_DIVERGENCE_UNSEEN

    _booking(fake, "b2", confirmation="", bookings_divergence={
        "motif": "modifie", "detail": "", "vu": True})
    seen = handlers.update_hearing({"hearing_id": "b2",
                                    "notes_append": "Rappeler."})
    assert handlers._BOOKINGS_DIVERGENCE_UNSEEN not in seen["warnings"]


def test_cancelling_says_the_outlook_copy_goes_and_keeps_it_in_dav(fake):
    _hearing(fake)
    before = _ctag(fake)
    payload = handlers.update_hearing({"hearing_id": "h1",
                                       "status": "annulée"})
    assert _stored(fake)["status"] == "annulée"
    assert payload["outlook_mirror"] == "removed"
    assert handlers._HEARING_CANCELLED in payload["warnings"]
    assert payload["previous_status"] == "confirmée"
    assert _ctag(fake) != before
    assert fake.peek("dav_sync/dossier:d1/tombstones/h1") is None


def test_undoing_a_cancellation_is_said_never_silent(fake):
    """Reopening an annulée hearing requires explicit status change and warns of agenda and Outlook return."""
    _hearing(fake, status="annulée")
    payload = handlers.update_hearing({"hearing_id": "h1",
                                       "status": "confirmée"})
    assert _stored(fake)["status"] == "confirmée"
    assert payload["previous_status"] == "annulée"
    assert payload["outlook_mirror"] == "follows"
    assert handlers._HEARING_UNCANCELLED in payload["warnings"]
    _booking(fake, "b1", confirmation="", status="annulée")
    _refused(handlers.update_hearing, {"hearing_id": "b1",
                                       "status": "confirmée"},
             match="`status` refusé")
    assert _stored(fake, "b1")["status"] == "annulée"
    _hearing(fake, "h2", status="annulée")
    notes_only = handlers.update_hearing({"hearing_id": "h2",
                                          "location": "Salle 1"})
    assert handlers._HEARING_UNCANCELLED not in notes_only["warnings"]


def test_terminee_is_refused_on_a_future_day_only(fake):
    _hearing(fake)
    before = _stored(fake)
    _refused(handlers.update_hearing, {"hearing_id": "h1",
                                       "status": "terminée"}, match="terminée")
    assert _stored(fake) == before
    _hearing(fake, "h2", start=_mtl(2026, 9, 20, 9))
    handlers.update_hearing({"hearing_id": "h2", "status": "terminée"})
    assert _stored(fake, "h2")["status"] == "terminée"


def test_notes_replace_append_and_their_ceiling(fake):
    _hearing(fake)
    handlers.update_hearing({"hearing_id": "h1",
                             "notes_append": "Salle 2.08."})
    notes = _stored(fake)["notes"]
    assert notes.startswith("Notes initiales.\n\n*Ajouté par Claude le ")
    assert notes.endswith("Salle 2.08.")

    handlers.update_hearing({"hearing_id": "h1", "notes": "Remplacées."})
    assert _stored(fake)["notes"] == "Remplacées."

    before = _stored(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "notes_append": "x" * 1990}, match="2000")
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "notes": "a", "notes_append": "b"},
             match="s'excluent")
    assert _stored(fake) == before


def test_an_append_repeats_so_the_tool_never_claims_idempotence(fake):
    """Repeated notes_append calls append twice, so update_hearing sets idempotentHint=False."""
    _hearing(fake)
    handlers.update_hearing({"hearing_id": "h1", "notes_append": "Ajout."})
    handlers.update_hearing({"hearing_id": "h1", "notes_append": "Ajout."})
    assert _stored(fake)["notes"].count("Ajout.") == 2
    descriptor = next(d for d in tools.list_tool_descriptors()
                      if d["name"] == "update_hearing")
    assert descriptor["annotations"]["idempotentHint"] is False

    _hearing(fake, "h2")
    args = {"hearing_id": "h2", "notes_append": "Une fois.",
            "idempotency_key": "cle-ajout-001"}
    handlers.update_hearing(dict(args))
    handlers.update_hearing(dict(args))
    assert _stored(fake, "h2")["notes"].count("Une fois.") == 1


def test_an_unsafe_link_is_refused_naming_the_field(fake):
    _hearing(fake)
    before = _stored(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "conference_uri": "javascript:alert(1)"},
             match="conference_uri")
    assert _stored(fake) == before
    payload = handlers.update_hearing(
        {"hearing_id": "h1", "conference_uri": "https://ex.com/v"})
    assert any("visioconférence" in w for w in payload["warnings"])
    payload = handlers.update_hearing(
        {"hearing_id": "h1", "modalite": "visioconférence",
         "reminder_minutes": 60})
    stored = _stored(fake)
    assert stored["modalite"] == "visioconférence"
    assert stored["reminder_minutes"] == 60
    assert not any("visioconférence" in w for w in payload["warnings"])


def test_a_reminder_outside_the_vocabulary_is_refused(fake):
    _hearing(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "reminder_minutes": 45},
             match="reminder_minutes")


def test_a_move_relocates_and_resnapshots_the_labels(fake):
    _hearing(fake)
    old, new = _ctag(fake, "d1"), _ctag(fake, "d2")
    payload = handlers.update_hearing({"hearing_id": "h1", "dossier_id": "d2"})
    stored = _stored(fake)
    assert stored["dossier_id"] == "d2"
    assert stored["dossier_file_number"] == "2026-002"
    assert stored["dossier_title"] == "Dossier 2026-002"
    assert stored["dav_href"] == "/dav/dossier-d2/h1.ics"
    assert payload["moved"] is True
    assert payload["previous_collection_cleared"] is True
    assert fake.peek("dav_sync/dossier:d1/tombstones/h1") is not None
    assert _ctag(fake, "d1") != old and _ctag(fake, "d2") != new


def test_a_move_to_an_unknown_dossier_is_refused_never_downgraded(fake):
    _hearing(fake)
    before = _stored(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "dossier_id": "absent"}, match="introuvable")
    assert _stored(fake) == before


def test_a_series_occurrence_moves_only_detached_in_the_same_write(
    fake, monkeypatch,
):
    _hearing(fake, serie_id="s1", serie_rule={"freq": "hebdomadaire"})
    before = _stored(fake)
    _refused(handlers.update_hearing,
             {"hearing_id": "h1", "dossier_id": "d2"}, match="detach_from_series")
    assert _stored(fake) == before

    logged = []
    monkeypatch.setattr(handlers, "log_hearing_series_event",
                        lambda event, sid, **kw: logged.append((event, sid, kw)))
    fake.reset_logs()
    payload = handlers.update_hearing({"hearing_id": "h1", "dossier_id": "d2",
                                       "detach_from_series": True})
    stored = _stored(fake)
    assert stored["serie_id"] == "" and stored["serie_rule"] is None
    assert stored["dossier_id"] == "d2"
    assert payload["detached"] is True and payload["previous_serie_id"] == "s1"
    assert len(_hearing_commits(fake)) == 1
    assert logged == [("series_unlinked", "s1",
                       {"hearing_id": "h1", "dossier_id": "d2",
                        "ctag_bumped": True, "via": "mcp"})]


def test_detaching_twice_is_a_safe_no_op(fake):
    _hearing(fake, serie_id="s1")
    handlers.update_hearing({"hearing_id": "h1", "detach_from_series": True})
    fake.reset_logs()
    again = handlers.update_hearing({"hearing_id": "h1",
                                     "detach_from_series": True})
    assert again["changed_fields"] == [] and again["detached"] is False
    assert any("aucune série" in w for w in again["warnings"])
    assert _hearing_commits(fake) == []


def test_a_same_key_retry_replays_without_writing_twice(fake):
    _hearing(fake)
    args = {"hearing_id": "h1", "title": "Révisé",
            "idempotency_key": "cle-update-1"}
    first = handlers.update_hearing(dict(args))
    fake.reset_logs()
    second = handlers.update_hearing(dict(args))
    assert second["idempotent_replay"] is True
    assert second["entity"]["etag"] == first["entity"]["etag"]
    assert _hearing_commits(fake) == []


def test_create_hearing_stores_and_echoes_the_new_fields(fake):
    payload = handlers.create_hearing({
        "dossier_id": "d1", "title": "Audience", "hearing_type": "audience",
        "date": "2026-11-03", "start_time": "09:30",
        "modalite": "visioconférence", "conference_uri": "https://ex.com/v",
        "reminder_minutes": 60, "status": "confirmée",
    })
    entity = payload["entity"]
    stored = _stored(fake, entity["id"])
    assert stored["modalite"] == "visioconférence"
    assert stored["conference_uri"] == "https://ex.com/v"
    assert stored["reminder_minutes"] == 60 and stored["status"] == "confirmée"
    assert (entity["status"], entity["modalite"], entity["reminder_minutes"]) == (
        "confirmée", "visioconférence", 60)
    assert entity["etag"] == stored["etag"]


def test_create_hearing_defaults_are_echoed(fake):
    payload = handlers.create_hearing({"title": "Rendez-vous",
                                       "date": "2026-11-03"})
    entity = payload["entity"]
    assert (entity["status"], entity["modalite"], entity["reminder_minutes"],
            entity["conference_uri"], entity["serie_id"], entity["source"]) == (
        "à_confirmer", "présentiel", 1440, "", "", "")


def test_an_all_day_end_is_described_as_it_is_emitted():
    """All-day end schema describes both single-day (inclusive date) and multi-day spans accurately."""
    from mcp import output_schemas

    text = output_schemas._hearing_entity_extra()["end"]["description"]
    assert "equal to `date` for a one-day event" in text
    start = datetime(2026, 11, 3, tzinfo=UTC)
    entity = handlers._hearing_entity({
        "id": "h", "title": "t", "all_day": True, "start_datetime": start,
        "end_datetime": start + timedelta(hours=1)})
    assert entity["end"] == entity["date"] == "2026-11-03"


def test_create_hearing_refuses_what_a_creation_cannot_record(fake):
    _refused(handlers.create_hearing,
             {"title": "X", "date": "2026-11-03", "status": "annulée"},
             match="status")
    _refused(handlers.create_hearing,
             {"title": "X", "date": "2026-11-03",
              "conference_uri": "data:text/html,x"}, match="conference_uri")
    assert fake.peek_collection("hearings") == {}


def _series_args(**over) -> dict:
    args = {"dossier_id": "d1", "title": "Suivi", "date": "2026-10-26",
            "start_time": "09:00", "frequency": "hebdomadaire", "count": 3,
            "idempotency_key": "cle-serie-001"}
    args.update(over)
    return args


def test_a_series_demands_its_key_and_writes_nothing_without_it(fake):
    args = _series_args()
    del args["idempotency_key"]
    err = _refused(handlers.create_hearing_series, args,
                   match="idempotency_key")
    assert err.reason == "idempotency_required"
    assert fake.peek_collection("hearings") == {}


def test_a_series_is_one_atomic_batch_that_carries_its_own_bump(
    fake, monkeypatch,
):
    def _no_second_bump(*_a, **_k):
        raise AssertionError("the series bumps INSIDE its batch")

    monkeypatch.setattr(handlers, "bump_ctag", _no_second_bump)
    logged = []
    monkeypatch.setattr(handlers, "log_hearing_series_event",
                        lambda event, sid, **kw: logged.append((event, sid, kw)))
    fake.reset_logs()
    before = _ctag(fake)

    payload = handlers.create_hearing_series(_series_args())

    stored = fake.peek_collection("hearings")
    assert len(stored) == 3
    serie_ids = {doc["serie_id"] for doc in stored.values()}
    assert serie_ids == {payload["serie_id"]} == {payload["entity"]["id"]}
    # Single atomic commit covers all occurrences and the CTag bump.
    (commit,) = [c for c in fake.commits
                 if any(p.startswith("hearings/") for _k, p in c.ops)]
    paths = {p for _k, p in commit.ops}
    assert {f"hearings/{i}" for i in stored} | {"dav_sync/dossier:d1"} <= paths
    assert _ctag(fake) != before
    assert payload["ctag_bumped"] is True and payload["dav_synced"] is True
    assert payload["occurrences_count"] == 3
    assert [o["etag"] for o in payload["occurrences"]] == [
        stored[o["id"]]["etag"] for o in payload["occurrences"]]
    assert payload["rule_label"] == "Chaque semaine — 3 occurrences"
    assert {(d["created_via"], d["updated_via"]) for d in stored.values()} == {
        ("mcp", "mcp")}
    assert all(d.get("mcp_updated_at") for d in stored.values())
    assert logged == [("series_created", payload["serie_id"],
                       {"occurrences": 3, "dossier_id": "d1",
                        "frequence": "hebdomadaire", "ctag_bumped": True,
                        "via": "mcp"})]


def test_a_series_keeps_nine_o_clock_across_the_dst_change(fake):
    """26 octobre, 2 et 9 novembre 2026 : le passage à l'heure normale (1er
    novembre) tombe au milieu — « 9 h » reste 9 h à Montréal."""
    payload = handlers.create_hearing_series(_series_args())
    starts = [o["start"] for o in payload["occurrences"]]
    assert starts == ["2026-10-26T09:00:00-04:00",
                      "2026-11-02T09:00:00-05:00",
                      "2026-11-09T09:00:00-05:00"]


@pytest.mark.parametrize("over, fragment", [
    ({"count": None}, "EXACTEMENT"),
    ({"until": "2026-12-01"}, "EXACTEMENT"),
    ({"count": 61}, "count"),
])
def test_the_bounds_are_refused_naming_them(fake, over, fragment):
    args = _series_args(**over)
    if args.get("count") is None:
        args.pop("count")
    _refused(handlers.create_hearing_series, args, match=fragment)
    assert fake.peek_collection("hearings") == {}


def test_a_series_past_the_ceiling_is_refused_never_truncated(fake):
    args = _series_args(until="2028-12-31")
    args.pop("count")
    _refused(handlers.create_hearing_series, args, match="60 occurrences")
    assert fake.peek_collection("hearings") == {}


def test_a_same_key_series_retry_is_the_first_series(fake):
    first = handlers.create_hearing_series(_series_args())
    second = handlers.create_hearing_series(_series_args())
    assert second["idempotent_replay"] is True
    assert second["serie_id"] == first["serie_id"]
    assert len(fake.peek_collection("hearings")) == 3


def test_an_until_series_on_a_closed_dossier_says_so(fake):
    args = _series_args(dossier_id="d3", until="2026-11-09")
    args.pop("count")
    payload = handlers.create_hearing_series(args)
    assert payload["occurrences_count"] == 3
    assert payload["dav_synced"] is False
    assert any("fermé" in w for w in payload["warnings"])


def _decide(hid="b1", *, key="cle-decision-1", etag=None, **over) -> dict:
    args = {"hearing_id": hid, "action": "confirmer",
            "expected_etag": etag if etag is not None else f"e-{hid}",
            "idempotency_key": key}
    args.update(over)
    return args


def test_confirming_links_the_contact_and_enters_dav(fake, graph):
    _booking(fake)
    _partie(fake)
    before = _ctag(fake, "")
    payload = handlers.decide_rendez_vous(_decide())
    stored = _stored(fake, "b1")
    assert stored["confirmation"] == "" and stored["partie_id"] == "p1"
    assert stored["updated_via"] == "mcp"
    assert payload["changed"] is True and payload["partie_liee"] is True
    assert payload["partie_id"] == "p1"
    assert payload["ctag_bumped"] is True and _ctag(fake, "") != before
    assert payload["entity"]["confirmation"] == ""
    assert payload["entity"]["etag"] == stored["etag"]
    assert payload["client_notified"] is False and graph == []


def test_confirming_without_a_matching_contact_is_refused_then_allowed(
    fake, graph,
):
    _booking(fake)
    before = _stored(fake, "b1")
    _refused(handlers.decide_rendez_vous, _decide(), match="lier_partie")
    assert _stored(fake, "b1") == before
    payload = handlers.decide_rendez_vous(_decide(lier_partie=False))
    assert _stored(fake, "b1")["confirmation"] == ""
    assert payload["partie_liee"] is False
    assert handlers._NO_CONTACT_LINKED in payload["warnings"]


def test_a_client_cancelled_request_cannot_be_confirmed(fake, graph):
    _booking(fake, confirmation="annulée_client")
    _refused(handlers.decide_rendez_vous, _decide(lier_partie=False),
             match="refuser")


def test_the_key_and_the_etag_are_both_demanded(fake, graph):
    _booking(fake)
    args = _decide()
    del args["idempotency_key"]
    assert _refused(handlers.decide_rendez_vous, args).reason == (
        "idempotency_required")
    args = _decide()
    del args["expected_etag"]
    _refused(handlers.decide_rendez_vous, args, match="expected_etag")
    assert _stored(fake, "b1")["confirmation"] == "à_confirmer"


def test_only_a_bookings_request_is_decided_here(fake, graph):
    _hearing(fake)
    _refused(handlers.decide_rendez_vous, _decide("h1"), match="update_hearing")


def test_a_refusal_sends_only_the_fixed_cancellation_text(fake, graph):
    """Refusal sends only verbatim REFUS_MOTIF to Graph; no free-text message reaches the client."""
    schema = tools.TOOLS["decide_rendez_vous"]["input_schema"]["properties"]
    free_strings = {k for k, v in schema.items()
                    if v.get("type") == "string" and "enum" not in v}
    assert free_strings == {"hearing_id", "expected_etag", "idempotency_key"}
    assert schema["hearing_id"]["maxLength"] == 64

    _booking(fake)
    before = _ctag(fake, "")
    payload = handlers.decide_rendez_vous(
        _decide(action="refuser", key="Écrivez-lui : désolé, je pars en vacances"))

    assert graph == [("EVT-b1", rendez_vous.REFUS_MOTIF)]
    assert _stored(fake, "b1")["confirmation"] == "refusée"
    assert payload["graph_cancelled"] is True
    assert payload["client_notified"] is True
    assert payload["cancellation_message"] == rendez_vous.REFUS_MOTIF
    assert payload["local_written"] is True
    assert payload["ctag_bumped"] is False and _ctag(fake, "") == before


def test_a_stale_refusal_never_reaches_outlook(fake, graph):
    _booking(fake)
    err = _refused(handlers.decide_rendez_vous,
                   _decide(action="refuser", etag="vieille"))
    assert err.reason == "stale_etag" and "list_hearings" in str(err)
    assert graph == []
    assert _stored(fake, "b1")["confirmation"] == "à_confirmer"


def test_a_same_key_refusal_retry_never_calls_outlook_twice(fake, graph):
    _booking(fake)
    handlers.decide_rendez_vous(_decide(action="refuser"))
    replay = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert replay["idempotent_replay"] is True
    assert len(graph) == 1


def test_refusing_again_with_another_key_is_a_no_op(fake, graph):
    _booking(fake)
    handlers.decide_rendez_vous(_decide(action="refuser"))
    again = handlers.decide_rendez_vous(
        _decide(action="refuser", key="cle-decision-2"))
    assert again["changed"] is False and len(graph) == 1
    assert handlers._DECISION_ALREADY_STORED in again["warnings"]


def test_a_local_failure_after_the_cancellation_is_a_warned_success(
    fake, graph,
):
    """Local failure after Graph cancellation succeeds with a warning and replays without a second Graph call."""
    _booking(fake)
    _fail_hearing_commits(fake)
    payload = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert graph == [("EVT-b1", rendez_vous.REFUS_MOTIF)]
    assert payload["graph_cancelled"] is True
    assert payload["local_written"] is False
    assert payload["entity"]["confirmation"] == "à_confirmer"
    assert handlers._REFUS_NON_INSCRIT_MCP in payload["warnings"]
    assert _stored(fake, "b1")["confirmation"] == "à_confirmer"

    replay = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert replay["idempotent_replay"] is True
    assert len(graph) == 1


def test_an_outlook_failure_still_refuses_with_the_manual_warning(
    fake, monkeypatch,
):
    monkeypatch.setattr(rendez_vous.Config, "bookings_configured", lambda: True)

    def failing(gid, motif=""):
        raise GraphError("down")

    monkeypatch.setattr(rendez_vous.graph_calendrier, "annuler_reservation",
                        failing)
    _booking(fake)
    payload = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert _stored(fake, "b1")["confirmation"] == "refusée"
    assert payload["graph_attempted"] is True
    assert payload["graph_cancelled"] is False
    assert payload["client_notified"] is False
    assert payload["cancellation_message"] is None
    assert rendez_vous.ANNULATION_OUTLOOK_ECHOUEE in payload["warnings"]


def test_removing_a_client_cancelled_request_never_calls_outlook(fake, graph):
    _booking(fake, confirmation="annulée_client")
    payload = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert graph == [] and payload["client_notified"] is False
    assert _stored(fake, "b1")["confirmation"] == "refusée"


def test_a_confirmed_rendez_vous_is_not_refused_here(fake, graph):
    """Confirmed Bookings events cannot be refused via decide_rendez_vous and point to Outlook."""
    _booking(fake, confirmation="")
    err = _refused(handlers.decide_rendez_vous, _decide(action="refuser"),
                   match="Outlook")
    assert "update_hearing" not in str(err)
    assert graph == []
    assert _stored(fake, "b1")["confirmation"] == ""


def _confirm_during_cancel(monkeypatch):
    """Simulate another tab confirming the Bookings request between version check and post-cancellation write."""
    calls = []
    monkeypatch.setattr(rendez_vous.Config, "bookings_configured", lambda: True)

    def cancel(gid, motif=""):
        calls.append((gid, motif))
        hearing_model.set_bookings_confirmation(gid.replace("EVT-", ""), "")

    monkeypatch.setattr(rendez_vous.graph_calendrier, "annuler_reservation",
                        cancel)
    return calls


def test_a_refusal_over_a_concurrent_confirmation_reports_its_dav_effect(
    fake, monkeypatch,
):
    """Refusal after concurrent confirmation wins, tombstones the event, and reports ctag_bumped."""
    _confirm_during_cancel(monkeypatch)
    _booking(fake)
    before = _ctag(fake, "")
    payload = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert _stored(fake, "b1")["confirmation"] == "refusée"
    assert fake.peek("dav_sync/general/tombstones/b1") is not None
    assert _ctag(fake, "") != before
    assert payload["ctag_bumped"] is True and payload["dav_synced"] is True
    assert handlers._REFUSED_OVER_A_CONFIRMATION in payload["warnings"]
    assert (handlers._REFUSED_OVER_A_CONFIRMATION_STALE_PHONE
            not in payload["warnings"])


def test_a_failed_retreat_from_the_phone_is_said(fake, monkeypatch):
    _confirm_during_cancel(monkeypatch)
    _booking(fake)

    def broken(*_a, **_k):
        raise RuntimeError("tombstone store down")

    monkeypatch.setattr(rendez_vous, "record_tombstone", broken)
    payload = handlers.decide_rendez_vous(_decide(action="refuser"))
    assert _stored(fake, "b1")["confirmation"] == "refusée"
    assert payload["ctag_bumped"] is False and payload["dav_synced"] is False
    assert handlers._REFUSED_OVER_A_CONFIRMATION_STALE_PHONE in (
        payload["warnings"])


def test_outlook_and_local_both_failing_never_reads_as_a_refusal(
    fake, monkeypatch,
):
    """When both Graph cancellation and local write fail, return a retryable error rather than partial refusal."""
    monkeypatch.setattr(rendez_vous.Config, "bookings_configured", lambda: True)

    def failing(gid, motif=""):
        raise GraphError("down")

    monkeypatch.setattr(rendez_vous.graph_calendrier, "annuler_reservation",
                        failing)
    _booking(fake)
    _fail_hearing_commits(fake)
    err = _refused(handlers.decide_rendez_vous, _decide(action="refuser"))
    message = str(err)
    assert "Rendez-vous refusé" not in message
    assert "rien n'a été fait" in message and "idempotency_key" in message
    assert "« encore en cours »" in message and "« interrompu »" in message
    assert "NOUVELLE clé" in message and "pending" in message
    assert _stored(fake, "b1")["confirmation"] == "à_confirmer"


def test_lier_partie_belongs_to_confirmer_only(fake, graph):
    _booking(fake)
    _refused(handlers.decide_rendez_vous,
             _decide(action="refuser", lier_partie=True), match="lier_partie")
    assert graph == []


def test_the_pending_mode_lists_the_requests_awaiting_a_decision(fake):
    _booking(fake, "b1")
    _booking(fake, "b2", confirmation="annulée_client",
             start=_mtl(2026, 10, 16, 9))
    _booking(fake, "b3", confirmation="refusée")
    _booking(fake, "b4", confirmation="")
    _hearing(fake)
    _partie(fake)
    payload = handlers.list_hearings({"bookings": "pending"})
    assert payload["mode"] == "bookings_pending"
    assert payload["window"] == {"from": None, "to": None}
    rows = payload["items"]
    assert [r["id"] for r in rows] == ["b1", "b2"]
    assert rows[0]["confirmation"] == "à_confirmer"
    assert rows[1]["confirmation"] == "annulée_client"
    assert rows[0]["client_nom"] == "Jean Tremblay"
    assert rows[0]["client_email"] == "client@ex.com"
    assert rows[0]["partie_suggeree_id"] == "p1"
    assert rows[0]["etag"] == "e-b1"


def test_an_unreadable_pending_list_is_a_refusal_never_an_empty_list(
    fake, monkeypatch,
):
    _booking(fake)
    _fail_queries_on(monkeypatch, fake, "hearings")
    _refused(handlers.list_hearings, {"bookings": "pending"},
             match=rendez_vous.LECTURE_IMPOSSIBLE)


def test_the_serie_mode_lists_the_whole_chain_past_included(fake):
    _hearing(fake, "h1", start=_mtl(2026, 9, 1, 9), serie_id="s1")
    _hearing(fake, "h2", start=_mtl(2026, 9, 8, 9), serie_id="s1")
    _hearing(fake, "h3", start=_mtl(2026, 9, 8, 9), serie_id="autre")
    payload = handlers.list_hearings({"serie_id": "s1"})
    assert payload["mode"] == "serie"
    assert [r["id"] for r in payload["items"]] == ["h1", "h2"]
    assert all(r["serie_id"] == "s1" for r in payload["items"])
    assert all("client_nom" not in r for r in payload["items"])


def test_the_serie_mode_pages_on_the_agenda_key(fake):
    for i in range(5):
        _hearing(fake, f"h{i}", start=_mtl(2026, 9, 1 + i, 9), serie_id="s1")
    first = handlers.list_hearings({"serie_id": "s1", "limit": 2})
    assert [r["id"] for r in first["items"]] == ["h0", "h1"]
    assert first["truncated"] is True
    second = handlers.list_hearings({"serie_id": "s1", "limit": 2,
                                     "cursor": first["next_cursor"]})
    assert [r["id"] for r in second["items"]] == ["h2", "h3"]


def test_an_unreadable_serie_is_a_refusal(fake, monkeypatch):
    _fail_queries_on(monkeypatch, fake, "hearings")
    _refused(handlers.list_hearings, {"serie_id": "s1"}, match="série")


@pytest.mark.parametrize("args, fragment", [
    ({"bookings": "pending", "serie_id": "s1"}, "s'excluent"),
    ({"bookings": "pending", "date_from": "2026-10-01"}, "date_from"),
    ({"serie_id": "s1", "dossier_id": "d1"}, "dossier_id"),
    ({"serie_id": ""}, "vide"),
])
def test_contradictory_modes_are_refused(fake, args, fragment):
    _refused(handlers.list_hearings, args, match=fragment)


def test_the_window_rows_carry_the_new_keys_and_never_a_requester(fake):
    _hearing(fake, start=datetime.now(UTC) + timedelta(days=3),
             serie_id="s1", reminder_minutes=60)
    _booking(fake, "b4", confirmation="",
             start=datetime.now(UTC) + timedelta(days=4))
    payload = handlers.list_hearings({})
    assert payload["mode"] == "window"
    rows = {r["id"]: r for r in payload["items"]}
    assert rows["h1"]["serie_id"] == "s1"
    assert rows["h1"]["reminder_minutes"] == 60
    assert rows["h1"]["source"] == "" and rows["b4"]["source"] == "bookings"
    for row in rows.values():
        assert not set(row) & {"confirmation", "client_nom", "client_email",
                               "partie_suggeree_id", "partie_suggeree_nom"}


def _mcp_sources() -> dict[str, str]:
    root = _ATHENA / "mcp"
    return {p.name: p.read_text(encoding="utf-8")
            for p in sorted(root.glob("*.py"))}


def test_the_only_connector_path_to_pending_requests_is_the_pending_mode():
    """Unconfirmed Bookings rows are unreachable except via list_hearings pending mode
    using the service's strict reader."""
    readers = {"lister_en_attente", "list_bookings_strict",
               "list_bookings_all"}
    reached_from: set[str] = set()
    for name, source in _mcp_sources().items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "include_unconfirmed":
                assert (isinstance(node.value, ast.Constant)
                        and node.value.value is False), (
                    f"{name} passes include_unconfirmed")
        for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Attribute) and sub.attr in readers:
                    reached_from.add(f"{name}:{fn.name}:{sub.attr}")
    assert reached_from == {"handlers.py:_hearing_selection:lister_en_attente"}



def test_series_and_decision_never_quote_notes_in_their_results(fake, graph):
    _booking(fake)
    decided = handlers.decide_rendez_vous(_decide(action="refuser"))
    series = handlers.create_hearing_series(_series_args(notes="Privilégié."))
    _hearing(fake)
    updated = handlers.update_hearing({"hearing_id": "h1",
                                       "notes": "Privilégié aussi."})
    for payload in (decided, series, updated):
        assert "Privilégié" not in repr(payload)


def test_the_bookings_consent_line_says_the_client_is_told():
    """Consent screen discloses that refusing a Bookings request cancels the client's Outlook meeting."""
    from mcp import disclosure

    (bookings,) = [f for f in disclosure.FAMILIES if f.key == "bookings"]
    assert "un refus annule la réunion Outlook" in bookings.consent_fr
    assert "<strong>en avise le client</strong>" in bookings.consent_fr


