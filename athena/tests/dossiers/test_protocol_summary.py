"""get_protocol_summary window and calendar-day overdue invariants (due today is not overdue)."""

import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from models import protocol as pmod  # noqa: E402


def _midnight_utc(d) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _step(offset_days: int, status: str = "à_venir", sid: str = "s") -> dict:
    today = datetime.now(timezone.utc).date()
    return {
        "id": sid,
        "title": "Étape",
        "status": status,
        "deadline_date": _midnight_utc(today + timedelta(days=offset_days)),
    }


def _summary(monkeypatch, steps: list[dict]) -> dict:
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": steps}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])
    return pmod.get_protocol_summary("d1")


def test_upcoming_compte_la_fenetre_et_la_nomme(monkeypatch):
    s = _summary(monkeypatch, [
        _step(2, sid="in-window"),
        _step(12, sid="out-of-window"),
        _step(30, sid="far"),
    ])
    assert s["upcoming"] == 1
    assert s["upcoming_window_days"] == pmod.UPCOMING_WINDOW_DAYS == 7
    expected = (datetime.now(timezone.utc).date() + timedelta(days=2))
    assert s["next_deadline_date"] == expected.isoformat()


def test_frontiere_de_fenetre_inclusive_a_sept_jours(monkeypatch):
    today = date(2026, 8, 5)
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": [
                 {"id": "j7", "title": "É", "status": "à_venir",
                  "deadline_date": _midnight_utc(date(2026, 8, 12))},
                 {"id": "j8", "title": "É", "status": "à_venir",
                  "deadline_date": _midnight_utc(date(2026, 8, 13))},
             ]}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])
    s = pmod.get_protocol_summary("d1", today)
    assert s["upcoming"] == 1


def test_due_aujourdhui_est_upcoming_jamais_overdue(monkeypatch):
    s = _summary(monkeypatch, [_step(0, sid="today")])
    assert s["overdue"] == 0
    assert s["upcoming"] == 1


def test_hier_est_overdue_meme_si_statut_pas_encore_bascule(monkeypatch):
    today = date(2026, 8, 5)
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": [{"id": "late", "title": "É", "status": "à_venir",
                        "deadline_date": _midnight_utc(date(2026, 8, 4))}]}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])
    s = pmod.get_protocol_summary("d1", today)
    assert s["overdue"] == 1
    assert s["upcoming"] == 0


def test_completee_ne_compte_nulle_part(monkeypatch):
    s = _summary(monkeypatch, [
        _step(-3, status="complété", sid="done-late"),
        _step(3, status="complété", sid="done-soon"),
    ])
    assert s["overdue"] == 0
    assert s["upcoming"] == 0
    assert s["completed"] == 2
    assert s["next_deadline_date"] is None


def test_branche_sans_protocole_porte_les_memes_cles(monkeypatch):
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: None)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [])
    s = pmod.get_protocol_summary("d1")
    assert s["has_protocol"] is False
    assert s["upcoming_window_days"] == pmod.UPCOMING_WINDOW_DAYS
    assert s["next_deadline_date"] is None


# ── Optional today parameter ─────────────────────────────────────────────


def _patch(monkeypatch, steps: list[dict]) -> None:
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": steps}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])


def test_sommaire_defaut_est_le_jour_montrealais(monkeypatch):
    """Default today uses Montréal civil day so UTC evening rollover never marks today overdue."""
    from utils import deadlines as dl

    monkeypatch.setattr(pmod.deadlines, "today_mtl",
                        lambda: date(2026, 8, 5))
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": [{"id": "s", "title": "É", "status": "à_venir",
                        "deadline_date": _midnight_utc(date(2026, 8, 5))}]}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])
    s = pmod.get_protocol_summary("d1")
    assert s["overdue"] == 0
    assert s["upcoming"] == 1


def test_sommaire_proroge_une_echeance_de_fin_de_semaine(monkeypatch):
    """Non-juridical deadlines prorogue to the next juridical day before overdue evaluation."""
    proto = {"id": "p1", "protocol_type": "cq_simplifié", "status": "actif",
             "steps": [{"id": "s", "title": "É", "status": "à_venir",
                        "deadline_date": _midnight_utc(date(2026, 7, 18))}]}
    monkeypatch.setattr(pmod, "get_protocol_for_dossier",
                        lambda did, active_only=True: proto)
    monkeypatch.setattr(pmod, "list_protocols_for_dossier", lambda did: [proto])
    assert pmod.get_protocol_summary("d1", date(2026, 7, 19))["overdue"] == 0
    assert pmod.get_protocol_summary("d1", date(2026, 7, 20))["overdue"] == 0
    assert pmod.get_protocol_summary("d1", date(2026, 7, 21))["overdue"] == 1
