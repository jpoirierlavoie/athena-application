"""Prescription event register (C.c.Q. interruption, reconnaissance, suspension, renonciation) and derive_prescription projection."""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import dossier as dmod

UTC = timezone.utc


def _d(y, m, day):
    return datetime(y, m, day, tzinfo=UTC)


# Freeze Montréal today so fixed fixture dates remain deterministic.
_FROZEN_TODAY = date(2026, 7, 30)


@pytest.fixture(autouse=True)
def _frozen_today(monkeypatch):
    monkeypatch.setattr(dmod.deadlines, "today_mtl", lambda: _FROZEN_TODAY)


def _doc(**over):
    base = {
        "prescription_type": "3_ans",
        "droit_action_date": _d(2023, 9, 21),
        "prescription_date": _d(2026, 9, 21),
        "prescription_events": [],
        "prise_action_date": None,
    }
    base.update(over)
    return base


# ── Normalisation ────────────────────────────────────────────────────────


def test_normalize_coerces_sorts_and_ids():
    doc = {"prescription_events": [
        {"type": "suspension", "date": "2025-03-01", "end_date": "2025-05-01"},
        {"type": "interruption_reconnaissance", "date": "2024-01-15"},
        {"type": "", "date": ""},
    ]}
    errors = dmod._normalize_prescription_events(doc)
    assert errors == []
    events = doc["prescription_events"]
    assert [e["type"] for e in events] == [
        "interruption_reconnaissance", "suspension",
    ]
    assert events[0]["date"] == _d(2024, 1, 15)
    assert events[1]["end_date"] == _d(2025, 5, 1)
    assert all(e["id"] for e in events)


def test_normalize_refuses_junk_loudly():
    doc = {"prescription_events": [
        {"type": "abrogation", "date": "2025-01-01"},
        {"type": "suspension", "date": "2025-01-01"},
        {"type": "suspension", "date": "2025-06-01",
         "end_date": "2025-01-01"},
        {"type": "interruption_depot", "date": "n'importe"},
    ]}
    errors = dmod._normalize_prescription_events(doc)
    assert len(errors) == 4
    assert doc["prescription_events"] == []


def test_normalize_never_injects_on_missing_key():
    """_normalize omits missing prescription_events key to prevent erasing stored arrays on merge."""
    doc = {"prescription_events": None}
    assert dmod._normalize_prescription_events(doc) == []
    assert doc["prescription_events"] == []


# ── Dérivation ───────────────────────────────────────────────────────────


def test_no_events_future_date_is_courante():
    derived = dmod.derive_prescription(_doc())
    assert derived["status"] == "courante"
    assert derived["date_effective"] == _d(2026, 9, 21)


def test_no_events_past_date_is_echue():
    derived = dmod.derive_prescription(
        _doc(prescription_date=_d(2024, 1, 15))
    )
    assert derived["status"] == "echue"


def test_depot_interrupts_with_no_effective_date():
    """Art. 2896 C.c.Q.: interruption lasts until judgment (effective_date is None)."""
    derived = dmod.derive_prescription(_doc(prescription_events=[
        {"type": "interruption_depot", "date": _d(2026, 5, 15)},
    ]))
    assert derived["status"] == "interrompue"
    assert derived["date_effective"] is None


def test_legacy_prise_action_date_folds_as_implicit_depot():
    derived = dmod.derive_prescription(
        _doc(prise_action_date=_d(2026, 5, 15))
    )
    assert derived["status"] == "interrompue"
    assert derived["date_effective"] is None


def test_reconnaissance_restarts_the_same_period():
    """Art. 2898 C.c.Q.: reconnaissance restarts the confirmed period without altering raw prescription_date."""
    doc = _doc(prescription_events=[
        {"type": "interruption_reconnaissance", "date": _d(2025, 3, 1)},
    ])
    derived = dmod.derive_prescription(doc)
    assert derived["status"] == "courante"
    assert derived["date_effective"] == _d(2028, 3, 1)
    assert doc["prescription_date"] == _d(2026, 9, 21)


def test_reconnaissance_without_confirmed_period_is_a_verifier():
    derived = dmod.derive_prescription(_doc(
        prescription_type="",
        prescription_date=None,
        prescription_events=[
            {"type": "interruption_reconnaissance", "date": _d(2025, 3, 1)},
        ],
    ))
    assert derived["status"] == "a_verifier"
    assert derived["date_effective"] is None


def test_suspension_shifts_by_its_duration():
    """Suspension shifts effective date by suspended days, then reports to next juridical day."""
    derived = dmod.derive_prescription(_doc(prescription_events=[
        {"type": "suspension", "date": _d(2025, 3, 1),
         "end_date": _d(2025, 5, 1)},
    ]))
    assert derived["status"] == "courante"
    assert derived["date_effective"] == _d(2026, 11, 23)


def test_status_reads_the_civil_calendar_of_the_prescription(monkeypatch):
    """Prescription uses the civil calendar (Dec 26 is a jour ouvrable under art. 2879 C.c.Q.)."""
    doc = _doc(droit_action_date=_d(2022, 12, 26),
               prescription_date=_d(2025, 12, 26))
    monkeypatch.setattr(dmod.deadlines, "today_mtl", lambda: date(2025, 12, 26))
    assert dmod.derive_prescription(doc)["status"] == "courante"
    monkeypatch.setattr(dmod.deadlines, "today_mtl", lambda: date(2025, 12, 27))
    assert dmod.derive_prescription(doc)["status"] == "echue"


def test_suspension_lands_on_26_december_and_stays_there():
    """Suspension forward report uses civil calendar, landing on Dec 26."""
    derived = dmod.derive_prescription(_doc(
        prescription_date=_d(2025, 11, 26),
        prescription_events=[
            {"type": "suspension", "date": _d(2025, 1, 1),
             "end_date": _d(2025, 1, 31)},
        ],
    ))
    assert derived["date_effective"] == _d(2025, 12, 26)


def test_depot_wins_over_everything_after():
    derived = dmod.derive_prescription(_doc(prescription_events=[
        {"type": "suspension", "date": _d(2024, 1, 1),
         "end_date": _d(2024, 2, 1)},
        {"type": "interruption_depot", "date": _d(2025, 6, 1)},
    ]))
    assert derived["status"] == "interrompue"


def test_imprescriptible_is_its_own_status():
    """Imprescriptible stays imprescriptible even with prescription_date=None."""
    derived = dmod.derive_prescription(_doc(
        prescription_type="imprescriptible", prescription_date=None,
    ))
    assert derived["status"] == "imprescriptible"
    assert derived["date_effective"] is None


def test_events_only_push_dates_later():
    """Events never pull effective date earlier than raw prescription_date, allowing server-side filtering."""
    doc = _doc()
    for events in (
        [{"type": "interruption_reconnaissance", "date": _d(2025, 3, 1)}],
        [{"type": "suspension", "date": _d(2025, 3, 1),
          "end_date": _d(2025, 4, 1)}],
    ):
        derived = dmod.derive_prescription(_doc(prescription_events=events))
        assert derived["date_effective"] >= doc["prescription_date"]


# ── Significations (art. 145/147 C.p.c.) ────────────────────────────────


def _doc_with_parties(**over):
    base = _doc(
        clients=[{"id": "c1", "name": "Jean Tremblay"}],
        opposing_parties=[{"id": "adv1", "name": "Solo inc."},
                          {"id": "adv2", "name": "M. Olivares"}],
    )
    base.update(over)
    return base


def test_significations_normalize_and_sort():
    doc = _doc_with_parties(significations=[
        {"partie_id": "adv2", "date": "2026-07-15", "mode": "huissier"},
        {"partie_id": "adv1", "date": "2026-07-10", "mode": "personnelle",
         "confirmee": True},
        {"partie_id": "", "date": ""},
    ])
    assert dmod._normalize_significations(doc) == []
    sigs = doc["significations"]
    assert [s["partie_id"] for s in sigs] == ["adv1", "adv2"]
    assert sigs[0]["confirmee"] is True
    assert all(s["id"] for s in sigs)


def test_signification_refuses_a_stranger():
    """Art. 145/147 C.p.c. service deadlines require a party belonging to the dossier."""
    doc = _doc_with_parties(significations=[
        {"partie_id": "inconnu", "date": "2026-07-15", "mode": "huissier"},
    ])
    errors = dmod._normalize_significations(doc)
    assert any("partie au dossier" in e for e in errors)


def test_signification_supersede_chain_must_reference_a_sibling():
    """superseded_by must reference an existing sibling signification entry."""
    doc = _doc_with_parties(significations=[
        {"id": "s1", "partie_id": "adv1", "date": "2026-07-15",
         "mode": "huissier"},
        {"id": "s2", "partie_id": "adv1", "date": "2026-07-21",
         "mode": "huissier"},
    ])
    assert dmod._normalize_significations(doc) == []
    doc2 = _doc_with_parties(significations=[
        {"id": "s1", "partie_id": "adv1", "date": "2026-07-15",
         "mode": "huissier", "superseded_by": "s2"},
        {"id": "s2", "partie_id": "adv1", "date": "2026-07-21",
         "mode": "huissier"},
    ])
    assert dmod._normalize_significations(doc2) == []
    doc3 = _doc_with_parties(significations=[
        {"id": "s1", "partie_id": "adv1", "date": "2026-07-15",
         "mode": "huissier", "superseded_by": "fantome"},
    ])
    errors = dmod._normalize_significations(doc3)
    assert any("référencer" in e for e in errors)


def test_signification_refuses_bad_mode_and_date():
    doc = _doc_with_parties(significations=[
        {"partie_id": "adv1", "date": "2026-07-15", "mode": "telepathie"},
        {"partie_id": "adv1", "date": "hier", "mode": "huissier"},
    ])
    errors = dmod._normalize_significations(doc)
    assert len(errors) == 2


# ── La couture des alertes ───────────────────────────────────────────────


def test_alerts_silence_and_rebase_through_the_seam(monkeypatch):
    now = datetime.now(UTC)
    cutoff = now + timedelta(days=60)
    in_window = _doc(prescription_date=now + timedelta(days=30))
    interrupted = _doc(
        prescription_date=now + timedelta(days=20),
        prescription_events=[
            {"type": "interruption_depot", "date": now - timedelta(days=5)},
        ],
    )
    pushed_out = _doc(
        prescription_date=now + timedelta(days=10),
        prescription_events=[{
            "type": "interruption_reconnaissance",
            "date": now - timedelta(days=30),
        }],
    )
    unverified = _doc(
        prescription_type="autre",
        prescription_date=now + timedelta(days=15),
        prescription_events=[{
            "type": "interruption_reconnaissance",
            "date": now - timedelta(days=10),
        }],
    )
    docs = [in_window, interrupted, pushed_out, unverified]
    for i, d in enumerate(docs):
        d["id"] = f"d{i}"

    class _Snap:
        def __init__(self, d):
            self._d = d

        def to_dict(self):
            return dict(self._d)

    query = mock.Mock()
    query.where.return_value = query
    query.order_by.return_value = query
    query.limit.return_value = query
    query.stream.return_value = [_Snap(d) for d in docs]
    monkeypatch.setattr(dmod, "db", mock.Mock(collection=lambda n: query))
    monkeypatch.setattr(dmod, "_migrate_parties", lambda d: d)

    alerts = dmod.list_prescription_alerts(cutoff)
    ids = [a["id"] for a in alerts]
    assert "d0" in ids
    assert "d1" not in ids
    assert "d2" not in ids
    assert "d3" in ids
    by_id = {a["id"]: a for a in alerts}
    assert by_id["d3"]["prescription_status"] == "a_verifier"
    assert by_id["d0"]["prescription_status"] == "courante"
    assert by_id["d0"]["prescription_date_effective"] is not None
