"""Year-sequential YYYY-FNNN invoice numbering allocated atomically inside create_invoice on the Montreal calendar."""

import os
import sys
import uuid
from datetime import date, datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import expense as expense_model
    from models import invoice
    from models import time_entry as time_entry_model

from tests._fake_firestore import install  # noqa: E402

UTC = timezone.utc
DOSSIER = "d1"
WHEN = datetime(2026, 6, 15, tzinfo=UTC)
COUNTER = "counters/invoices-2026"


@pytest.fixture
def fake(monkeypatch):
    f = install(monkeypatch, invoice, time_entry_model, expense_model)
    monkeypatch.setattr(invoice, "today_mtl", lambda: date(2026, 6, 15))
    f.seed("parties/p1", {"id": "p1", "type": "individual",
                          "first_name": "Jean", "last_name": "Tremblay"})
    return f


def _entry(fake, eid: str, *, etag: str = "e0") -> str:
    fake.seed(f"timeentries/{eid}", {
        "id": eid, "dossier_id": DOSSIER, "date": WHEN,
        "description": "Rédaction", "hours": 1.0, "rate": 30000,
        "amount": 30000, "billable": True, "invoiced": False,
        "invoice_id": None, "etag": etag,
    })
    return eid

_ISSUED = {
    "dossier_id": DOSSIER, "date": WHEN,
    "client_id": "p1", "client_name": "Jean Tremblay",
    "billing_address": {"name": "Jean Tremblay", "street": "", "unit": "",
                        "city": "", "province": "QC", "postal_code": ""},
    "gst_number": "123456789 RT0001", "qst_number": "1234567890 TQ0001",
}


def _create(fake, eid: str = ""):
    eid = eid or _entry(fake, f"te-{uuid.uuid4().hex[:8]}")
    return invoice.create_invoice(DOSSIER, [eid], [], dict(_ISSUED))


def _number(fake) -> str:
    doc, errors = _create(fake)
    assert errors == [], errors
    return doc["invoice_number"]



def test_sequence_annuelle_monotone(fake):
    assert [_number(fake) for _ in range(3)] == [
        "2026-F001", "2026-F002", "2026-F003"]
    assert fake.peek(COUNTER)["seq"] == 3


def test_compteur_existant_continue_sans_reamorcage(fake):
    fake.seed(COUNTER, {"seq": 30})
    assert _number(fake) == "2026-F031"


def test_amorcage_ignore_les_numeros_par_dossier(fake):
    fake.seed_collection("invoices", {
        "i1": {"id": "i1", "invoice_number": "2026-F007"},
        "i2": {"id": "i2", "invoice_number": "2026-F012"},
        "i3": {"id": "i3", "invoice_number": "2026-001-05"},
        "i4": {"id": "i4", "invoice_number": "2026-028-02"},
    })
    assert _number(fake) == "2026-F013"


def test_amorcage_sans_facture_annuelle_demarre_a_f001(fake):
    fake.seed("invoices/i1", {"id": "i1", "invoice_number": "2026-001-05"})
    assert _number(fake) == "2026-F001"


def test_millesime_de_montreal(fake, monkeypatch):
    monkeypatch.setattr(invoice, "today_mtl", lambda: date(2030, 12, 31))
    assert _number(fake) == "2030-F001"
    assert fake.peek("counters/invoices-2030")["seq"] == 1


def test_debordement_a_quatre_chiffres_apres_f999(fake):
    fake.seed(COUNTER, {"seq": 999})
    assert _number(fake) == "2026-F1000"


def test_scan_max_invoice_seq_tolere_les_suffixes_non_numeriques(fake):
    fake.seed_collection("invoices", {
        "i1": {"id": "i1", "invoice_number": "2026-F009"},
        "i2": {"id": "i2", "invoice_number": "2026-Fxx"},
        "i3": {"id": "i3", "invoice_number": ""},
    })
    assert invoice._scan_max_invoice_seq("2026-F") == 9



def test_un_conflit_de_source_ne_brule_aucun_numero(fake, monkeypatch):
    """Une source modifiée en concurrence fait avorter la création sans consommer de numéro au compteur."""
    fake.seed(COUNTER, {"seq": 7})
    eid = _entry(fake, "te1")
    real_get = time_entry_model.get_time_entry
    rivaled = []

    def _pre_read_then_rival(entry_id):
        doc = real_get(entry_id)
        if not rivaled:
            stored = fake.peek(f"timeentries/{entry_id}")
            stored.update(hours=2.0, amount=60000, etag="rival")
            fake.external_write(f"timeentries/{entry_id}", stored)
            rivaled.append(entry_id)
        return doc

    monkeypatch.setattr(time_entry_model, "get_time_entry", _pre_read_then_rival)
    doc, errors = _create(fake, eid)
    assert doc is None
    assert "modifiées ou facturées entre-temps" in errors[0]
    assert fake.peek(COUNTER)["seq"] == 7, "un avortement a brûlé un numéro"
    assert fake.peek_collection("invoices") == {}
    assert fake.peek(f"timeentries/{eid}")["invoiced"] is False

    monkeypatch.setattr(time_entry_model, "get_time_entry", real_get)
    assert _number(fake) == "2026-F008"


def test_le_compteur_est_lu_dans_la_transaction_et_commis_avec_la_facture(fake):
    """L'allocation du numéro s'exécute dans la même transaction que la facture."""
    fake.seed(COUNTER, {"seq": 4})
    fake.reset_logs()
    doc, errors = _create(fake)
    assert errors == [], errors
    counter_commits = [c for c in fake.commits
                       if any(path == COUNTER for _kind, path in c.ops)]
    assert len(counter_commits) == 1
    paths = {path for _kind, path in counter_commits[0].ops}
    assert f"invoices/{doc['id']}" in paths
    assert counter_commits[0].transaction is not None
    assert any(r.transactional and COUNTER in r.paths for r in fake.reads), (
        "le compteur doit être relu DANS la transaction de la facture"
    )


def test_deux_premieres_factures_de_l_annee_concurrentes_ne_partagent_pas_un_numero(
    fake,
):
    """Deux créations initiales de l'année s'arbitrent sur le compteur lors du rejeu transactionnel."""
    eid = _entry(fake, "te-late")
    fired = []

    def _winner_commits_first(info):
        if not fired and any(p == COUNTER for _k, p in info.ops):
            fired.append(info.index)
            fake.external_write(COUNTER, {"seq": 1})

    remove = fake.add_commit_hook(_winner_commits_first)
    try:
        doc, errors = _create(fake, eid)
    finally:
        remove()
    assert errors == [], errors
    assert fired, "the rival commit never ran — the test proves nothing"
    assert doc["invoice_number"] == "2026-F002"
    assert fake.peek(COUNTER)["seq"] == 2


def test_un_echec_d_allocation_fait_avorter_la_creation(fake, monkeypatch):
    def _boom(_prefix):
        raise RuntimeError("scan indisponible")

    monkeypatch.setattr(invoice, "_scan_max_invoice_seq", _boom)
    eid = _entry(fake, "te1")
    doc, errors = _create(fake, eid)
    assert doc is None
    assert errors == [
        "Impossible de générer le numéro de facture. Veuillez réessayer."]
    assert fake.peek_collection("invoices") == {}
    assert fake.peek(COUNTER) is None
    assert fake.peek(f"timeentries/{eid}")["invoiced"] is False


def test_l_allocateur_autonome_n_existe_plus():
    assert not hasattr(invoice, "_generate_invoice_number")
