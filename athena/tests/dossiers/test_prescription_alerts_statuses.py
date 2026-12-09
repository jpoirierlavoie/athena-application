"""Prescription alerts include both actif and en_attente dossiers via per-status indexed queries."""

import logging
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

with mock.patch("google.cloud.firestore.Client"):
    from models import dossier as dmod

from tests._fake_firestore import install  # noqa: E402

UTC = timezone.utc
NOW = datetime.now(UTC).replace(microsecond=0)
CUTOFF = NOW + timedelta(days=60)


def _dossier(did: str, status: str, days: int, **over) -> dict:
    doc = {
        "id": did, "file_number": f"2026-{did}", "title": f"Dossier {did}",
        "status": status, "prescription_type": "3_ans",
        "prescription_date": NOW + timedelta(days=days),
        "clients": [], "opposing_parties": [],
    }
    doc.update(over)
    return doc


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch, dmod)


def _seed(fake, *docs: dict) -> None:
    for d in docs:
        fake.seed(f"dossiers/{d['id']}", d)


def test_an_en_attente_dossier_still_alerts(fake):
    _seed(fake, _dossier("a1", "en_attente", 10))
    alerts = dmod.list_prescription_alerts(CUTOFF)
    assert [a["id"] for a in alerts] == ["a1"]
    assert alerts[0]["prescription_status"] == "courante"


def test_open_statuses_alert_and_closed_ones_do_not(fake):
    _seed(
        fake,
        _dossier("act", "actif", 20),
        _dossier("att", "en_attente", 5),
        _dossier("fer", "fermé", 3),
        _dossier("arc", "archivé", 4),
    )
    ids = [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)]
    assert sorted(ids) == ["act", "att"]


def test_the_two_statuses_merge_into_one_chronology(fake):
    _seed(
        fake,
        _dossier("a30", "actif", 30),
        _dossier("w10", "en_attente", 10),
        _dossier("a5", "actif", 5),
        _dossier("w40", "en_attente", 40),
    )
    ids = [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)]
    assert ids == ["a5", "w10", "a30", "w40"]


def test_the_derivation_still_silences_an_interrupted_en_attente_dossier(fake):
    _seed(
        fake,
        _dossier("att", "en_attente", 10,
                 prise_action_date=NOW - timedelta(days=2)),
        _dossier("act", "actif", 12),
    )
    assert [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)] == ["act"]


def test_the_window_full_warning_is_judged_per_query(fake, caplog):
    _seed(
        fake,
        *[_dossier(f"a{i}", "actif", i + 1) for i in range(3)],
        _dossier("w1", "en_attente", 50),
    )
    with caplog.at_level(logging.WARNING, logger=dmod.logger.name):
        alerts = dmod.list_prescription_alerts(CUTOFF, limit=3)
    ids = [a["id"] for a in alerts]
    assert "w1" in ids and len(ids) == 4
    full = [r.getMessage() for r in caplog.records
            if "result window full" in r.getMessage()]
    assert len(full) == 1 and "status=actif" in full[0]


def test_one_failed_status_query_never_hides_the_other(fake, monkeypatch):
    _seed(fake, _dossier("act", "actif", 10), _dossier("att", "en_attente", 5))
    real_collection = fake.collection

    class _Exploding:
        def __init__(self, inner):
            self._inner = inner

        def where(self, *a, filter=None, **k):  # noqa: A002 — SDK keyword
            if filter is not None and getattr(filter, "value", None) == "en_attente":
                raise RuntimeError("lecture impossible")
            return self._inner.where(*a, filter=filter, **k)

    monkeypatch.setattr(
        fake, "collection", lambda name: _Exploding(real_collection(name))
    )
    assert [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)] == ["act"]


def test_a_dossier_read_by_both_queries_alerts_once(monkeypatch):
    doc = _dossier("flip", "actif", 10)

    class _Snap:
        def to_dict(self):
            return dict(doc)

    query = mock.Mock()
    query.where.return_value = query
    query.order_by.return_value = query
    query.limit.return_value = query
    query.stream.return_value = [_Snap()]
    monkeypatch.setattr(dmod, "db", mock.Mock(collection=lambda n: query))
    assert [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)] == ["flip"]


def test_every_query_is_one_status_equality_on_the_existing_index(monkeypatch):
    """Uses one status== query per status (no 'in' + order_by) to match the existing composite index."""
    filters: list[tuple[str, str, object]] = []
    orders: list[str] = []
    query = mock.Mock()

    def _where(filter=None):  # noqa: A002 — SDK keyword
        filters.append((filter.field_path, filter.op_string, filter.value))
        return query

    query.where.side_effect = _where
    query.order_by.side_effect = lambda field: orders.append(field) or query
    query.limit.return_value = query
    query.stream.return_value = []
    monkeypatch.setattr(dmod, "db", mock.Mock(collection=lambda n: query))

    dmod.list_prescription_alerts(CUTOFF)

    status_filters = [f for f in filters if f[0] == "status"]
    assert status_filters == [
        ("status", "==", s) for s in dmod.PRESCRIPTION_ALERT_STATUSES
    ]
    assert set(dmod.PRESCRIPTION_ALERT_STATUSES) == {"actif", "en_attente"}
    assert all(op != "in" for _, op, _ in filters)
    assert orders == ["prescription_date"] * 2


def test_a_row_the_derivation_cannot_read_alerts_unverified(fake, monkeypatch):
    """Unreadable derivation emits a_verifier alert on raw date instead of dropping the query."""
    _seed(fake, _dossier("bad", "actif", 10), _dossier("ok", "en_attente", 20))
    real = dmod.derive_prescription

    def _derive(doc):
        if doc.get("id") == "bad":
            raise ValueError("événement illisible")
        return real(doc)

    monkeypatch.setattr(dmod, "derive_prescription", _derive)
    by_id = {a["id"]: a for a in dmod.list_prescription_alerts(CUTOFF)}
    assert set(by_id) == {"bad", "ok"}
    assert by_id["bad"]["prescription_status"] == "a_verifier"
    assert by_id["bad"]["prescription_date_effective"] is None


def test_a_row_the_party_migration_cannot_read_never_drops_its_query(fake, caplog):
    """Unreadable party migration on one dossier alerts as stored and logs id-only ERROR without dropping siblings."""
    _seed(
        fake,
        _dossier("bad", "actif", 10, clients=[{"name": "Sans identifiant"}]),
        _dossier("ok", "actif", 20),
    )
    with caplog.at_level(logging.ERROR, logger="pallas.unexpected"):
        by_id = {a["id"]: a for a in dmod.list_prescription_alerts(CUTOFF)}
    assert set(by_id) == {"bad", "ok"}
    assert by_id["bad"]["prescription_status"] == "courante"
    errors = [r for r in caplog.records
              if r.name == "pallas.unexpected"
              and "row migration failed" in r.getMessage()]
    assert len(errors) == 1
    assert errors[0].json_fields["dossier_id"] == "bad"
    assert "Sans identifiant" not in errors[0].getMessage()


def test_a_failed_status_query_is_an_error_not_a_warning(fake, monkeypatch, caplog):
    """Failed status query logs at ERROR for Error Reporting."""
    _seed(fake, _dossier("act", "actif", 10))
    real_collection = fake.collection

    class _Exploding:
        def __init__(self, inner):
            self._inner = inner

        def where(self, *a, filter=None, **k):  # noqa: A002 — SDK keyword
            if filter is not None and getattr(filter, "value", None) == "en_attente":
                raise RuntimeError("lecture impossible")
            return self._inner.where(*a, filter=filter, **k)

    monkeypatch.setattr(
        fake, "collection", lambda name: _Exploding(real_collection(name))
    )
    with caplog.at_level(logging.ERROR, logger="pallas.unexpected"):
        assert [a["id"] for a in dmod.list_prescription_alerts(CUTOFF)] == ["act"]
    errors = [r for r in caplog.records
              if r.name == "pallas.unexpected"
              and "status query failed" in r.getMessage()]
    assert len(errors) == 1
    assert errors[0].json_fields["status"] == "en_attente"
