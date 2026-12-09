"""Contrôles d'intégrité de scripts/verify_trust_integrity : écarts, notes historiques, lectures stables et codes de sortie."""

import contextlib
import json
import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from unittest import mock

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import admin_ledger, fee_payment, trust
    from scripts import verify_trust_integrity as vti

from tests._accounting_history import (  # noqa: E402
    FEE_PAYEE,
    legacy_fee_entry,
    legacy_fee_reversal,
    legacy_trust_entry,
)
from tests._fake_firestore import install  # noqa: E402
from tests._releve import completer  # noqa: E402

UTC = timezone.utc


def _d(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, tzinfo=UTC)


def _at(m: int, d: int, h: int = 12, y: int = 2026) -> datetime:
    return datetime(y, m, d, h, tzinfo=UTC)



def _fake_modules() -> list:
    mods = [m for n, m in sorted(sys.modules.items())
            if n.startswith("models.") and getattr(m, "db", None) is not None]
    return mods + [vti]


@pytest.fixture
def fake(monkeypatch):
    f = install(monkeypatch, *_fake_modules())
    f.seed("trust_accounts/acc1", {
        "id": "acc1", "name": "Général", "status": "actif",
        "account_type": "général", "book_balance": 0, "bank_balance": 0,
        "etag": "e0",
    })
    for did, cid, name in (("dos1", "c1", "Jean Tremblay"),
                           ("dos2", "c2", "Marie Roy")):
        f.seed(f"dossiers/{did}", {
            "id": did, "file_number": f"2026-00{did[-1]}", "title": "T c. X",
            "client_ids": [cid], "clients": [{"id": cid, "name": name}],
            "trust_balance": 0, "trust_balance_by_client": {},
            "trust_cleared_by_client": {},
        })
    f.seed("admin_accounts/ops1", {
        "id": "ops1", "name": "Opérations", "status": "actif",
        "account_type": "opérations", "ledger_balance": 0, "etag": "a0",
    })
    return f


def _today(monkeypatch, iso: str) -> None:
    from utils import deadlines as dl

    frozen = datetime.fromisoformat(iso)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.astimezone(tz)

    monkeypatch.setattr(dl, "datetime", _Clock)


def _set(fake, path: str, **fields) -> None:
    fake.external_write(path, {**fake.peek(path), **fields})


def _tx(tx_id: str) -> str:
    return f"trust_transactions/{tx_id}"


def _entry(**over) -> dict:
    d = {
        "account_id": "acc1", "direction": "recette", "amount": 100000,
        "purpose": "dépôt_client", "method": "chèque", "counterparty": "Client",
        "dossier_id": "dos1", "client_id": "c1", "date": _d(2026, 9, 1),
        "description": "", "reference": "",
    }
    d.update(over)
    return d


def _create(**over) -> dict:
    entry, errs = trust.create_transaction(_entry(**over))
    assert errs == [], errs
    return entry


def _clear(tx_id: str, day: datetime) -> None:
    _, errs = trust.clear_transaction(tx_id, day)
    assert errs == [], errs


def _run(capsys) -> tuple[int, str]:
    code = vti.main()
    return code, capsys.readouterr().out


@contextlib.contextmanager
def _without_lock_floor(monkeypatch):
    """Écritures sans garde de plancher de conciliation pour reproduire des données historiques."""
    with monkeypatch.context() as m:
        m.setattr(trust, "_read_lock_floor", lambda account_id, txn=None: None)
        yield


def _september(fake, monkeypatch, *, clear_r2_before_close: bool = False):
    _today(monkeypatch, "2026-09-20T16:00:00+00:00")
    r1 = _create(amount=100000, date=_d(2026, 9, 1))
    _clear(r1["id"], _d(2026, 9, 2))
    r2 = _create(amount=50000, date=_d(2026, 9, 3))
    statement = 100000
    if clear_r2_before_close:
        _clear(r2["id"], _d(2026, 9, 4))
        statement = 150000
    rec, errs = trust.create_reconciliation("acc1", _d(2026, 9, 5), statement)
    assert errs == [], errs
    _, errs = completer(trust, rec["id"], [])
    assert errs == [], errs
    _set(fake, _tx(r1["id"]), created_at=_at(9, 1), updated_at=_at(9, 2))
    _set(fake, _tx(r2["id"]), created_at=_at(9, 3),
         updated_at=_at(9, 4) if clear_r2_before_close else _at(9, 3))
    _set(fake, f"trust_reconciliations/{rec['id']}", completed_date=_at(9, 6))
    return r1, r2, rec


def _july(fake, monkeypatch):
    _today(monkeypatch, "2026-07-25T16:00:00+00:00")
    r1 = _create(amount=100000, date=_d(2026, 7, 10))
    _clear(r1["id"], _d(2026, 7, 11))
    r2 = _create(amount=50000, date=_d(2026, 7, 12))
    rec, errs = trust.create_reconciliation("acc1", _d(2026, 7, 15), 100000)
    assert errs == [], errs
    _, errs = completer(trust, rec["id"], [])
    assert errs == [], errs
    _set(fake, _tx(r1["id"]), created_at=_at(7, 10), updated_at=_at(7, 11))
    _set(fake, _tx(r2["id"]), created_at=_at(7, 12), updated_at=_at(7, 12))
    _set(fake, f"trust_reconciliations/{rec['id']}", completed_date=_at(7, 16))
    return r1, r2, rec


def _late_clear(fake, monkeypatch, tx_id: str, day: datetime, at: datetime) -> None:
    with _without_lock_floor(monkeypatch):
        _clear(tx_id, day)
    _set(fake, _tx(tx_id), updated_at=at)


def _transfer(fake) -> dict:
    """Virement à deux volets produit par le modèle actuel ; la forme historique est dans ``_legacy_transfer``."""
    leg, errs = trust.create_inter_dossier_transfer(
        "acc1", "dos1", "c1", "dos2", "c2", 20000, "instruction", "virement", ""
    )
    assert errs == [], errs
    return leg


def _legacy_transfer(fake) -> dict:
    """Forme historique où le premier volet portait le solde net de la paire."""
    leg = _transfer(fake)
    pair = fake.peek(_tx(leg["related_transaction_id"]))
    _set(fake, _tx(leg["id"]), balance_after_account=pair["balance_after_account"])
    return leg



def test_un_registre_coherent_passe_sans_ecart_ni_note(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    deb = _create(direction="déboursé", amount=30000, purpose="déboursé_tiers",
                  counterparty="Huissier", date=_d(2026, 9, 10))
    _fee_payment(fake, amount=20000, date=_d(2026, 9, 10))
    _transfer(fake)
    _, errs = trust.reverse_transaction(deb["id"], "chèque perdu")
    assert errs == []
    code, out = _run(capsys)
    assert code == 0, out
    assert "✅ Aucun écart" in out
    assert "Notes à revoir" not in out


def test_une_compensation_datee_dans_la_periode_mais_faite_avant_la_cloture_passe(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch, clear_r2_before_close=True)
    code, out = _run(capsys)
    assert code == 0, out



def test_une_compensation_datee_dans_une_periode_deja_close_est_un_ecart(
    fake, monkeypatch, capsys
):
    _, r2, rec = _september(fake, monkeypatch)
    _late_clear(fake, monkeypatch, r2["id"], _d(2026, 9, 4), _at(9, 10))
    code, out = _run(capsys)
    assert code == 1, out
    assert f"conciliation {rec['id']} (fin de période 2026-09-05" in out
    assert "ne se re-prouve plus à sa fin de période — écart -50000 cents" in out
    assert (f"(écriture {r2['id']}): compensée au 2026-09-04 APRÈS la clôture "
            f"de la période qui couvre cette date") in out


def test_une_compensation_devenue_indatable_par_une_contre_passation_est_une_note(
    fake, monkeypatch, capsys
):
    _, r2, _ = _september(fake, monkeypatch)
    _late_clear(fake, monkeypatch, r2["id"], _d(2026, 9, 4), _at(9, 10))
    _, errs = trust.reverse_transaction(r2["id"], "dépôt refusé")
    assert errs == []
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {r2['id']}): compensée au 2026-09-04, dans la période "
            f"de la conciliation") in out
    assert "à vérifier au relevé" in out
    assert "APRÈS la clôture" not in out


@pytest.mark.parametrize(
    "completed, pre_as_of",
    [
        # Boundary timestamp separates legacy reconciliations from as-of completion format.
        (datetime(2026, 7, 30, 1, 0, tzinfo=UTC), True),
        (datetime(2026, 7, 30, 3, 0, tzinfo=UTC), False),
        (None, True),
    ],
)
def test_une_conciliation_de_l_ancien_code_est_une_note_pas_un_ecart(
    fake, monkeypatch, capsys, completed, pre_as_of
):
    _, r2, rec = _july(fake, monkeypatch)
    _set(fake, f"trust_reconciliations/{rec['id']}", completed_date=completed)
    _late_clear(fake, monkeypatch, r2["id"], _d(2026, 7, 13), _at(8, 10))
    code, out = _run(capsys)
    reproof = "ne se re-prouve plus à sa fin de période — écart -50000 cents"
    assert reproof in out
    notes = out.split("Notes à revoir", 1)[1] if "Notes à revoir" in out else ""
    if pre_as_of:
        assert code == 2, out
        assert "✅ Aucun écart" in out
        assert reproof in notes
        assert "avant la conciliation « as-of » du 2026-07-29" in notes
        if completed is not None:
            assert "APRÈS la clôture" in notes
            assert "(ancienne conciliation : à revoir avec l'avocat)" in notes
    else:
        assert code == 1, out
        assert reproof not in notes
        assert "APRÈS la clôture" in out.split("Notes à revoir")[0]


def test_un_contexte_as_of_illisible_est_un_ecart_jamais_un_passage(
    fake, monkeypatch, capsys
):
    _, _, rec = _september(fake, monkeypatch)

    def _boom(*_a, **_kw):
        raise RuntimeError("lecture impossible")

    monkeypatch.setattr(trust, "reconciliation_as_of_context", _boom)
    code, out = _run(capsys)
    assert code == 1, out
    assert f"conciliation {rec['id']}" in out
    assert "contexte as-of illisible (RuntimeError)" in out



def test_une_ecriture_compensee_sans_date_de_compensation_est_un_ecart(
    fake, monkeypatch, capsys
):
    r1, _, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r1["id"]), cleared_date=None)
    code, out = _run(capsys)
    assert code == 1, out
    assert f"(écriture {r1['id']}): compensée sans date de compensation" in out


def test_une_compensation_anterieure_a_l_ecriture_ou_future_est_un_ecart(
    fake, monkeypatch, capsys
):
    r1, _, _ = _september(fake, monkeypatch)
    deb = _create(direction="déboursé", amount=10000, purpose="déboursé_tiers",
                  counterparty="Huissier", date=_d(2026, 9, 12))
    _clear(deb["id"], _d(2026, 9, 14))
    _set(fake, _tx(r1["id"]), cleared_date=_d(2026, 8, 31))
    _set(fake, _tx(deb["id"]), cleared_date=_d(2026, 9, 25))
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {r1['id']}): compensée le 2026-08-31, avant sa propre "
            f"date (2026-09-01)") in out
    assert f"(écriture {deb['id']}): date de compensation 2026-09-25 dans le futur" in out


def test_l_ancien_code_de_conciliation_datant_une_ecriture_posterieure_est_une_note(
    fake, monkeypatch, capsys
):
    _, _, rec = _july(fake, monkeypatch)
    r3 = _create(amount=30000, date=_d(2026, 7, 20))
    _set(fake, f"trust_reconciliations/{rec['id']}", completed_date=_at(7, 21))
    _set(fake, _tx(r3["id"]), status="compensée", cleared_date=_d(2026, 7, 15),
         reconciliation_id=rec["id"], created_at=_at(7, 20), updated_at=_at(7, 21))
    account = fake.peek("trust_accounts/acc1")
    _set(fake, "trust_accounts/acc1", bank_balance=account["bank_balance"] + 30000)
    dossier = fake.peek("dossiers/dos1")
    _set(fake, "dossiers/dos1", trust_cleared_by_client={
        "c1": dossier["trust_cleared_by_client"]["c1"] + 30000})
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {r3['id']}): compensée le 2026-07-15, avant sa propre "
            f"date (2026-07-20) — par la conciliation {rec['id']}") in out



def test_une_date_qui_recule_dans_la_sequence_est_un_ecart(fake, monkeypatch, capsys):
    _, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), date=_d(2026, 8, 31))
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"seq 2 (écriture {r2['id']}): datée du 2026-08-31, alors qu'une "
            f"écriture antérieure dans la séquence est datée du 2026-09-01") in out


def test_une_ecriture_datee_dans_le_futur_est_un_ecart(fake, monkeypatch, capsys):
    _, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), date=_d(2026, 9, 25))
    code, out = _run(capsys)
    assert code == 1, out
    assert f"(écriture {r2['id']}): datée du 2026-09-25, dans le futur" in out


def test_un_numero_de_sequence_duplique_est_un_ecart(fake, monkeypatch, capsys):
    _, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), sequence=1)
    code, out = _run(capsys)
    assert code == 1, out
    assert "compte acc1: numéro de séquence 1 dupliqué" in out



def _fee_payment(fake, *, recette: bool = True, **over) -> dict:
    """Paiement d'honoraires atomique (``recette=False`` reconstruit le cas historique sans recette liée)."""
    fake.seed("invoices/inv1", {
        "id": "inv1", "invoice_number": "2026-F001", "dossier_id": "dos1",
        "status": "envoyée", "total": 50000, "amount_due": 50000,
        "amount_paid": 0, "retainer_applied": 0,
    })
    data = _entry(**{
        "direction": "déboursé", "amount": 30000, "purpose": "virement_honoraires",
        "counterparty": FEE_PAYEE, "invoice_id": "inv1", "date": _d(2026, 9, 10),
        **over,
    })
    if not recette:
        return legacy_fee_entry(data)
    result, errs = fee_payment.create_fee_payment(
        data, admin_account_id="ops1", allow_external_ref=True)
    assert errs == [], errs
    return result["trust_entry"]


def _admin_recette(fee: dict, **over) -> dict:
    """Recette d'administration liée par mot-clé ``trust_transaction_id``."""
    data = {
        "account_id": "ops1",
        "kind": "encaissement_facture" if fee.get("invoice_id") else "recette_autre",
        "amount": fee["amount"], "method": "virement", "counterparty": "Fidéicommis",
        "date": fee["date"], "description": "Paiement d'honoraires du fidéicommis",
        "invoice_id": fee.get("invoice_id"),
    }
    data.update(over)
    recette, errs = admin_ledger.create_transaction(
        data, trust_transaction_id=fee["id"])
    assert errs == [], errs
    return recette


def test_un_paiement_d_honoraires_retire_par_traite_est_une_note_art_58(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    _set(fake, _tx(fee["id"]), method="traite")
    code, out = _run(capsys)
    assert code == 2, out
    assert "✅ Aucun écart" in out
    assert (f"(écriture {fee['id']}): paiement d'honoraires retiré par « Traite » "
            f"— l'art. 58") in out


def test_un_paiement_d_honoraires_sur_une_facture_a_provision_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    _set(fake, "invoices/inv1", retainer_applied=10000)
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {fee['id']}): paiement d'honoraires tiré sur la facture "
            f"2026-F001, qui impute déjà une provision de 10000 cents") in out


def test_un_paiement_d_honoraires_pour_la_facture_d_un_autre_client_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    _set(fake, "invoices/inv1", client_id="c-autre")
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {fee['id']}): paiement d'honoraires tiré des fonds du "
            f"client c1 pour la facture 2026-F001, adressée au client c-autre "
            f"du dossier — refusé depuis la décision D21 (2026-09-29).") in out


def test_un_paiement_d_honoraires_a_un_autre_beneficiaire_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    other = _fee_payment(fake, amount=10000)
    _set(fake, _tx(other["id"]), counterparty="Huissier Gagnon")
    same = _fee_payment(fake, amount=10000)
    _set(fake, _tx(same["id"]), counterparty=f"  {FEE_PAYEE.upper()} ")
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {other['id']}): paiement d'honoraires dont le "
            f"bénéficiaire n'est ni l'avocat ni son cabinet") in out
    assert "Gagnon" not in out
    assert f"(écriture {same['id']}): paiement d'honoraires dont le" not in out


def test_un_profil_du_cabinet_illisible_est_un_ecart_jamais_un_passage(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    _fee_payment(fake, amount=10000)
    fake.seed("settings/cabinet", {"nom": "Me Jason Poirier Lavoie",
                                   "organisation": ""})
    server = fake._fake_server
    real = server.batch_get_documents

    def failing(request, metadata=None, **kw):
        if any(d.endswith("/settings/cabinet") for d in request["documents"]):
            raise RuntimeError("firestore indisponible")
        return real(request, metadata=metadata, **kw)

    monkeypatch.setattr(server, "batch_get_documents", failing)
    code, out = _run(capsys)
    assert code == 1, out
    assert ("profil du cabinet (Paramètres) illisible — le contrôle du "
            "bénéficiaire des paiements d'honoraires (D23, art. 58) n'a pas "
            "été fait") in out


def test_une_facture_liee_illisible_est_un_ecart(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    server = fake._fake_server
    real = server.batch_get_documents

    def failing(request, metadata=None, **kw):
        if any(d.endswith("/invoices/inv1") for d in request["documents"]):
            raise RuntimeError("firestore indisponible")
        return real(request, metadata=metadata, **kw)

    monkeypatch.setattr(server, "batch_get_documents", failing)
    code, out = _run(capsys)
    assert code == 1, out
    assert f"(écriture {fee['id']}): facture liée inv1 illisible" in out


def test_un_retrait_en_especes_est_une_note_art_57(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    cash = _create(direction="déboursé", amount=20000, purpose="déboursé_tiers",
                   counterparty="Huissier", date=_d(2026, 9, 10))
    _set(fake, _tx(cash["id"]), method="comptant")
    code, out = _run(capsys)
    assert code == 2, out
    assert f"(écriture {cash['id']}): retrait en espèces — interdit par l'art. 57" in out


def test_le_remboursement_en_especes_de_l_art_72_n_est_pas_signale(
    fake, monkeypatch, capsys
):
    """L'exception de l'art. 72, telle que le modèle l'inscrit : rembourser
    en espèces une somme de 7 500 $ ou plus reçue en espèces."""
    _september(fake, monkeypatch)
    receipt = _create(amount=800000, method="comptant", date=_d(2026, 9, 10))
    _clear(receipt["id"], _d(2026, 9, 11))
    refund = _create(direction="déboursé", amount=300000, purpose="remise_client",
                     method="comptant", counterparty="Client",
                     cash_receipt_id=receipt["id"], date=_d(2026, 9, 12))
    code, out = _run(capsys)
    assert code == 0, out
    assert refund["id"] not in out


def test_une_ecriture_inscrite_apres_la_cloture_mais_datee_dans_la_periode_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    with _without_lock_floor(monkeypatch):
        late = _create(amount=10000, date=_d(2026, 9, 4))
    _set(fake, _tx(late["id"]), created_at=_at(9, 10), updated_at=_at(9, 10))
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {late['id']}): inscrite le 2026-09-10 08:00 mais datée "
            f"du 2026-09-04, dans la période déjà close de la conciliation") in out


def test_une_correction_contre_passee_a_son_tour_est_une_note(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    deb = _create(direction="déboursé", amount=10000, purpose="déboursé_tiers",
                  counterparty="Huissier", date=_d(2026, 9, 10))
    rev, errs = trust.reverse_transaction(deb["id"], "erreur")
    assert errs == []
    _set(fake, _tx(rev["id"]), reversed_by_id="tx-historique")
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {rev['id']}): correction contre-passée à son tour "
            f"(par tx-historique)") in out


def test_un_seul_volet_d_un_virement_contre_passe_est_une_note(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    leg = _transfer(fake)
    _set(fake, _tx(leg["id"]), reversed_by_id="tx-historique")
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {leg['id']}): un seul volet du virement inter-dossiers a "
            f"été contre-passé (autre volet {leg['related_transaction_id']})") in out


def test_un_virement_inter_dossiers_a_un_seul_volet_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    single = legacy_trust_entry(_entry(
        direction="déboursé", amount=10000, purpose="virement_inter_dossiers",
        counterparty="Marie Roy", date=_d(2026, 9, 10)))
    pair_leg = _transfer(fake)
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {single['id']}): virement inter-dossiers à un seul volet "
            f"(Déboursé de 10000 cents)") in out
    assert f"(écriture {pair_leg['id']}): virement inter-dossiers" not in out


def test_un_objet_qui_contredit_le_sens_est_une_note(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    bad = legacy_trust_entry(_entry(
        direction="déboursé", amount=10000, purpose="dépôt_client",
        counterparty="Huissier", date=_d(2026, 9, 10)))
    ok = _create(direction="déboursé", amount=10000, purpose="règlement",
                 counterparty="Me X", date=_d(2026, 9, 10))
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {bad['id']}): objet « Dépôt du client » inscrit en "
            f"déboursé — l'objet dit une recette ; ce couple est refusé à toute "
            f"nouvelle écriture depuis la décision D24 (2026-09-29).") in out
    assert f"(écriture {ok['id']}): objet" not in out
    assert vti.trust.PURPOSE_DIRECTIONS is trust.PURPOSE_DIRECTIONS



def test_un_virement_neuf_inscrit_le_solde_courant_exact_de_ses_deux_volets(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    book = fake.peek("trust_accounts/acc1")["book_balance"]
    leg = _transfer(fake)
    stored = fake.peek(_tx(leg["id"]))
    pair = fake.peek(_tx(leg["related_transaction_id"]))
    assert stored["balance_after_account"] == book - leg["amount"]
    assert pair["balance_after_account"] == book
    assert fake.peek("trust_accounts/acc1")["book_balance"] == book
    txs = sorted(fake.peek_collection("trust_transactions").values(),
                 key=lambda t: t["sequence"])
    assert [t["balance_after_account"] for t in txs] == \
        trust.recompute_running_balances(txs, "journal")
    code, out = _run(capsys)
    assert code == 0, out
    assert "balance_after_account" not in out


def test_le_premier_volet_d_un_ancien_virement_est_une_note_pas_un_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    leg = _legacy_transfer(fake)
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {leg['id']}): premier volet d'un virement "
            f"inter-dossiers inscrit avant le lot 5") in out
    assert "balance_after_account stocké" not in out


@pytest.mark.parametrize("damage", ["autre_montant", "pas_un_virement", "volet_recette"])
def test_tout_autre_solde_courant_faux_reste_un_ecart(fake, monkeypatch, capsys, damage):
    _september(fake, monkeypatch)
    leg = _transfer(fake)
    stored = fake.peek(_tx(leg["id"]))
    if damage == "autre_montant":
        target, figure = leg["id"], stored["balance_after_account"] + 1
    elif damage == "volet_recette":
        pair = fake.peek(_tx(leg["related_transaction_id"]))
        target, figure = pair["id"], pair["balance_after_account"] + leg["amount"]
    else:
        deb = _create(direction="déboursé", amount=20000, purpose="déboursé_tiers",
                      counterparty="Huissier", date=_d(2026, 9, 20))
        target = deb["id"]
        figure = fake.peek(_tx(deb["id"]))["balance_after_account"] + 20000
    _set(fake, _tx(target), balance_after_account=figure)
    code, out = _run(capsys)
    assert code == 1, out
    assert "balance_after_account stocké" in out
    assert "premier volet d'un virement" not in out


def test_une_ecriture_annulee_n_est_pas_un_retrait(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    result, errs = fee_payment.reverse_fee_payment(fee["id"], "chèque perdu")
    assert errs == [], errs
    assert len(result["admin_reversals"]) == 1
    assert fake.peek(_tx(fee["id"]))["status"] == "annulée"
    _set(fake, _tx(fee["id"]), method="traite")
    code, out = _run(capsys)
    assert code == 0, out



def test_un_solde_stocke_sans_aucune_ecriture_est_un_ecart(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    _set(fake, "dossiers/dos2", trust_balance=5000,
         trust_balance_by_client={"c2": 5000}, trust_cleared_by_client={"c2": 5000})
    code, out = _run(capsys)
    assert code == 1, out
    assert ("dossier dos2/c2: solde stocké (livres 5000 cents, compensé 5000 "
            "cents) sans aucune écriture au registre") in out
    assert "dossier dos2: trust_balance stocké 5000 sans aucune écriture au registre" in out


def test_un_client_a_decouvert_est_un_ecart(fake, monkeypatch, capsys):
    """La contre-passation d'une recette déjà déboursée contourne à dessein le contrôle de découvert et expose le découvert."""
    _september(fake, monkeypatch)
    rec2 = _create(amount=100000, dossier_id="dos2", client_id="c2",
                   date=_d(2026, 9, 10))
    _clear(rec2["id"], _d(2026, 9, 11))
    _create(direction="déboursé", amount=100000, dossier_id="dos2", client_id="c2",
            purpose="remise_client", counterparty="Marie Roy", date=_d(2026, 9, 12))
    _, errs = trust.reverse_transaction(rec2["id"], "chèque sans provision")
    assert errs == []
    code, out = _run(capsys)
    assert code == 1, out
    assert ("dossier dos2/c2: découvert en fidéicommis — solde aux livres "
            "-100000 cents, fonds compensés -100000 cents") in out
    assert "trust_cleared_by_client stocké" not in out


def test_les_codes_de_sortie_sont_epingles(fake, monkeypatch, capsys):
    """0 propre · 1 écart(s) · 2 notes seulement — une note n'est jamais
    confondue avec un registre propre."""
    _september(fake, monkeypatch)
    assert _run(capsys)[0] == 0
    cash = _create(direction="déboursé", amount=20000, purpose="déboursé_tiers",
                   counterparty="Huissier", date=_d(2026, 9, 10))
    _set(fake, _tx(cash["id"]), method="comptant")
    assert _run(capsys)[0] == 2
    _set(fake, "trust_accounts/acc1", book_balance=1)
    assert _run(capsys)[0] == 1



def _recettes_of(fake, fee_id: str) -> list[dict]:
    return [r for r in fake.peek_collection("admin_transactions").values()
            if r.get("trust_transaction_id") == fee_id]


def test_un_paiement_d_honoraires_sans_recette_apres_la_regle_d4_est_un_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake, recette=False)
    _set(fake, _tx(fee["id"]), created_at=_at(9, 10))
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {fee['id']}): paiement d'honoraires de 30000 cents sorti "
            f"du fidéicommis sans aucune recette d'administration qui l'adosse "
            f"(D-4)") in out.split("Notes à revoir")[0]


def test_un_paiement_d_honoraires_sans_recette_avant_la_regle_d4_est_une_note(
    fake, monkeypatch, capsys
):
    _today(monkeypatch, "2026-08-17T16:00:00+00:00")
    dep = _create(amount=100000, date=_d(2026, 8, 10))
    _clear(dep["id"], _d(2026, 8, 11))
    fee = _fee_payment(fake, recette=False, date=_d(2026, 8, 17))
    _set(fake, _tx(dep["id"]), created_at=_at(8, 10), updated_at=_at(8, 11))
    before_d4 = datetime(2026, 8, 17, 15, 0, tzinfo=UTC)
    _set(fake, _tx(fee["id"]), created_at=before_d4, updated_at=before_d4)
    code, out = _run(capsys)
    assert code == 2, out
    notes = out.split("Notes à revoir", 1)[1]
    assert f"(écriture {fee['id']}): paiement d'honoraires de 30000 cents" in notes
    assert "avant la règle D-4 du 2026-08-17" in notes


def test_une_recette_inscrite_a_la_main_apres_le_bandeau_est_une_note(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake, recette=False)
    _set(fake, _tx(fee["id"]), created_at=_at(9, 10))
    # Invoice sized for both encaissements so live-balance cap does not reject the second seed.
    _set(fake, "invoices/inv1", total=100000, amount_due=100000)
    recette, errs = admin_ledger.create_transaction({
        "account_id": "ops1", "kind": "encaissement_facture", "amount": 29999,
        "method": "virement", "counterparty": "Fidéicommis",
        "date": _d(2026, 9, 11), "invoice_id": "inv1",
    })
    assert errs == []
    assert _run(capsys)[0] == 1
    manual, errs = admin_ledger.create_transaction({
        "account_id": "ops1", "kind": "encaissement_facture", "amount": 30000,
        "method": "virement", "counterparty": "Fidéicommis",
        "date": _d(2026, 9, 11), "invoice_id": "inv1",
    })
    assert errs == []
    code, out = _run(capsys)
    assert code == 2, out
    notes = out.split("Notes à revoir", 1)[1]
    assert (f"(écriture {fee['id']}): paiement d'honoraires de 30000 cents sans "
            f"recette d'administration LIÉE ; une recette non liée du même "
            f"montant existe ({manual['id']})") in notes
    assert recette["id"] not in out


def test_une_recette_datee_avant_son_paiement_d_honoraires_est_une_note_d16(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake, recette=False)
    early = _admin_recette(fee, date=_d(2026, 9, 9))
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"(écriture {fee['id']}): recette d'administration {early['id']} "
            f"datée du 2026-09-09, AVANT le paiement d'honoraires qu'elle porte "
            f"(2026-09-10)") in out.split("Notes à revoir", 1)[1]


def test_une_recette_qui_ne_couvre_pas_le_paiement_est_un_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake, recette=False)
    _admin_recette(fee, amount=20000)
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {fee['id']}): paiement d'honoraires de 30000 cents, mais "
            f"les recettes d'administration encore debout qui le portent "
            f"totalisent 20000 cents") in out


def test_un_virement_partage_entre_deux_recettes_passe_mais_une_seule_contre_passee_non(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake, recette=False)
    first = _admin_recette(fee, amount=10000)
    _admin_recette(fee, amount=20000)
    assert _run(capsys)[0] == 0
    legacy_fee_reversal(fee["id"], "chèque perdu")
    _, errs = admin_ledger.reverse_transaction(
        first["id"], "Contre-passation du virement au fidéicommis", allow_linked=True)
    assert errs == []
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {fee['id']}): paiement d'honoraires annulé, mais 20000 "
            f"cents de recette d'administration liée restent debout") in out


def test_un_paiement_contre_passe_dont_la_recette_reste_debout_est_un_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    fee = _fee_payment(fake)
    _clear(fee["id"], _d(2026, 9, 11))
    legacy_fee_reversal(fee["id"], "honoraires remboursés")
    assert fake.peek(_tx(fee["id"]))["status"] == "compensée"
    code, out = _run(capsys)
    assert code == 1, out
    [recette] = _recettes_of(fake, fee["id"])
    assert (f"(écriture {fee['id']}): paiement d'honoraires contre-passé, mais "
            f"30000 cents de recette d'administration liée restent debout "
            f"({recette['id']})") in out


def test_une_recette_liee_a_une_ecriture_qui_n_est_pas_un_paiement_est_un_ecart(
    fake, monkeypatch, capsys
):
    r1, _, _ = _september(fake, monkeypatch)
    recette = _admin_recette({"id": r1["id"], "amount": 5000, "date": _d(2026, 9, 10)})
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"recette(s) d'administration {recette['id']} (5000 cents) liée(s) à "
            f"l'écriture du fidéicommis {r1['id']}, qui n'est pas un paiement "
            f"d'honoraires du registre") in out


def test_un_registre_d_administration_illisible_est_un_ecart(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    _fee_payment(fake)
    server = fake._fake_server
    real = server.run_query

    def failing(request, metadata=None, **kw):
        if request["parent"].endswith("/documents") and any(
            s.collection_id == "admin_transactions"
            for s in request["structured_query"].from_
        ):
            raise RuntimeError("firestore indisponible")
        return real(request, metadata=metadata, **kw)

    monkeypatch.setattr(server, "run_query", failing)
    code, out = _run(capsys)
    assert code == 1, out
    assert "registre d'administration illisible (RuntimeError)" in out



def test_une_ecriture_validee_pendant_la_lecture_ne_fabrique_pas_d_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    real = vti._account_transactions
    raced = []

    def racing(account_id):
        if not raced:
            raced.append(_create(amount=10000, date=_d(2026, 9, 15)))
        return real(account_id)

    monkeypatch.setattr(vti, "_account_transactions", racing)
    code, out = _run(capsys)
    assert raced, "the concurrent write must have happened"
    assert code == 0, out
    assert "book_balance stocké" not in out
    assert "nouvelle passe" in out


def test_un_paiement_d_honoraires_valide_pendant_la_lecture_ne_fabrique_pas_d_ecart(
    fake, monkeypatch, capsys
):
    _september(fake, monkeypatch)
    real = vti._check_client_balances
    raced = []

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        if not raced:
            raced.append(_fee_payment(fake, date=_d(2026, 9, 15)))
        return result

    monkeypatch.setattr(vti, "_check_client_balances", racing)
    code, out = _run(capsys)
    assert raced
    assert code == 0, out
    assert "qui n'est pas un paiement d'honoraires du registre" not in out


def test_un_registre_qui_change_a_chaque_passe_est_un_ecart_nomme(
    fake, monkeypatch, capsys
):
    """Une lecture instable entre passes retourne le code d'écart 1 plutôt qu'une fausse validation."""
    _september(fake, monkeypatch)
    real = vti._account_transactions
    writes = []

    def racing(account_id):
        writes.append(_create(amount=100 + len(writes), date=_d(2026, 9, 15)))
        return real(account_id)

    monkeypatch.setattr(vti, "_account_transactions", racing)
    code, out = _run(capsys)
    assert code == 1, out
    assert len(writes) == vti.STABLE_READ_ATTEMPTS
    assert (f"le registre a changé pendant chacune des "
            f"{vti.STABLE_READ_ATTEMPTS} passes") in out


def test_une_lecture_stable_ne_fait_qu_une_passe(fake, monkeypatch, capsys):
    _september(fake, monkeypatch)
    real = vti.collect
    passes = []

    def counting():
        passes.append(1)
        return real()

    monkeypatch.setattr(vti, "collect", counting)
    code, out = _run(capsys)
    assert code == 0, out
    assert passes == [1]
    assert "nouvelle passe" not in out


def test_chaque_ecriture_des_deux_registres_deplace_le_releve(fake, monkeypatch):
    """Chaque écriture réécrit son document compte dans la transaction, condition du relevé de stabilité multi-passes."""
    _today(monkeypatch, "2026-09-20T16:00:00+00:00")
    marks = vti._write_marks()

    def moved() -> bool:
        nonlocal marks
        now = vti._write_marks()
        changed = now != marks
        marks = now
        return changed

    r = _create(amount=100000, date=_d(2026, 9, 1))
    assert moved(), "trust create"
    _clear(r["id"], _d(2026, 9, 2))
    assert moved(), "trust clear"
    d = _create(direction="déboursé", amount=1000, purpose="déboursé_tiers",
                counterparty="Huissier", date=_d(2026, 9, 3))
    assert moved()
    fee = _fee_payment(fake, date=_d(2026, 9, 10))
    assert moved(), "fee payment + admin recette"
    admin_row = _recettes_of(fake, fee["id"])[0]
    _, errs = admin_ledger.clear_transaction(admin_row["id"], _d(2026, 9, 11))
    assert errs == [] and moved(), "admin clear"
    _, errs = trust.reverse_transaction(d["id"], "chèque perdu")
    assert errs == [] and moved(), "trust reverse"
    _, errs = trust.create_inter_dossier_transfer(
        "acc1", "dos1", "c1", "dos2", "c2", 20000, "instruction", "virement", "")
    assert errs == [] and moved(), "trust transfer"
    rec, errs = trust.create_reconciliation("acc1", _d(2026, 9, 5), 100000)
    assert errs == []
    moved()
    _, errs = completer(trust, rec["id"], [])
    assert errs == [] and moved(), "trust reconciliation completed"

_KEY_LINE = re.compile(r"\[([0-9a-f]{10})\] (.*)")


def _key_of(out: str, fragment: str) -> str:
    keys = [m.group(1) for line in out.splitlines()
            for m in [_KEY_LINE.search(line)] if m and fragment in m.group(2)]
    assert len(keys) == 1, (fragment, out)
    return keys[0]


def _review_file(tmp_path, *keys: str) -> str:
    path = tmp_path / "revue.json"
    path.write_text(json.dumps([
        {"cle": k, "revu_le": "2026-10-06", "motif": f"Revu avec l'avocat ({k})."}
        for k in keys
    ]), encoding="utf-8")
    return str(path)


def _run_with(capsys, *argv: str) -> tuple[int, str]:
    code = vti.main(list(argv))
    return code, capsys.readouterr().out


def _seven_pm(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 23, tzinfo=UTC)


def test_la_feuille_de_l_art_38_ordonne_par_jour_puis_par_sequence(fake, monkeypatch):
    _today(monkeypatch, "2026-09-20T16:00:00+00:00")
    first = _create(amount=10000, date=_d(2026, 9, 10))
    second = _create(amount=20000, date=_d(2026, 9, 10))
    third = _create(amount=30000, date=_d(2026, 9, 10))
    _set(fake, _tx(first["id"]), date=_seven_pm(2026, 9, 10))

    rows, truncated = trust.list_register("acc1", _d(2026, 9, 10), _d(2026, 9, 10))
    assert not truncated
    assert [r["id"] for r in rows] == [first["id"], second["id"], third["id"]]
    assert [r["balance_after_account"] for r in rows] == [10000, 30000, 60000]


def test_une_date_qui_porte_une_heure_est_une_note(fake, monkeypatch, capsys):
    r1, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), date=_seven_pm(2026, 9, 3))
    _set(fake, _tx(r1["id"]), cleared_date=_seven_pm(2026, 9, 2))
    code, out = _run(capsys)
    assert code == 2, out
    assert (f"seq 2 (écriture {r2['id']}): date de l'écriture enregistrée "
            f"2026-09-03 23:00 UTC (2026-09-03 19:00 à Montréal)") in out
    assert "L'application la lit partout comme le 2026-09-03" in out
    assert (f"seq 1 (écriture {r1['id']}): date de compensation enregistrée "
            f"2026-09-02 23:00 UTC") in out


def test_un_numero_absent_est_un_ecart_que_la_revue_peut_reconnaitre(
    fake, monkeypatch, capsys, tmp_path
):
    _today(monkeypatch, "2026-09-02T16:00:00+00:00")
    _create(amount=100000, date=_d(2026, 9, 1))
    wrong = _create(amount=40000, date=_d(2026, 9, 2))
    reversal, errs = trust.reverse_transaction(wrong["id"], "saisie en double")
    assert errs == [], errs
    _today(monkeypatch, "2026-09-20T16:00:00+00:00")
    _create(amount=5000, date=_d(2026, 9, 3))
    assert _run(capsys)[0] == 0
    fake.external_delete(_tx(wrong["id"]))
    fake.external_delete(_tx(reversal["id"]))

    code, out = _run(capsys)
    assert code == 1, out
    gap = "compte acc1: numéro(s) 2–3 absent(s) du registre"
    assert gap in out
    assert "stocké" not in out

    key = _key_of(out, gap)
    code, out = _run_with(capsys, "--revue", _review_file(tmp_path, key))
    assert code == 0, out
    assert "Constats déjà revus (1)" in out
    assert f"[{key}] {gap}" in out
    assert "revu le 2026-10-06 — Revu avec l'avocat" in out


def test_un_compteur_en_deca_du_plus_haut_numero_est_un_ecart_jamais_revu(
    fake, monkeypatch, capsys, tmp_path
):
    _september(fake, monkeypatch)
    _set(fake, "counters/trust-acc1", seq=1)
    code, out = _run(capsys)
    assert code == 1, out
    line = ("compte acc1: compteur de séquence 1 en deçà du plus haut numéro "
            "inscrit (2)")
    assert line in out
    key = _key_of(out, line)
    code, out = _run_with(capsys, "--revue", _review_file(tmp_path, key))
    assert code == 1, out
    assert f"la revue {key} ne s'applique pas" in out


def test_une_note_revue_ne_compte_plus_et_revient_si_l_ecriture_change(
    fake, monkeypatch, capsys, tmp_path
):
    """Une note revue reste listée sans compter jusqu'à ce qu'une modification d'écriture invalide sa clé."""
    _, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), date=_seven_pm(2026, 9, 3))
    code, out = _run(capsys)
    assert code == 2, out
    key = _key_of(out, f"(écriture {r2['id']}): date de l'écriture")
    review = _review_file(tmp_path, key)

    code, out = _run_with(capsys, "--revue", review)
    assert code == 0, out
    assert "Constats déjà revus (1)" in out
    assert "Notes à revoir" not in out

    _set(fake, _tx(r2["id"]), description="ajoutée hors de l'application")
    code, out = _run_with(capsys, "--revue", review)
    assert code == 2, out
    assert "Notes à revoir avec l'avocat (1)" in out
    assert "Revues sans constat correspondant (1)" in out
    assert key in out.split("Revues sans constat correspondant")[1]


@pytest.mark.parametrize("content", [
    lambda key: "{pas du json",
    lambda key: json.dumps({"autre": []}),
    lambda key: json.dumps([{"cle": "zz", "revu_le": "2026-10-06", "motif": "x"}]),
    lambda key: json.dumps([{"cle": key, "revu_le": "06/10/2026", "motif": "x"}]),
    lambda key: json.dumps([{"cle": key, "revu_le": "2026-10-06", "motif": "  "}]),
    lambda key: json.dumps([
        {"cle": key, "revu_le": "2026-10-06", "motif": "revu"},
        {"cle": key, "revu_le": "2026-10-06", "motif": "en double"},
    ]),
])
def test_un_fichier_de_revue_mal_forme_est_un_ecart_et_ne_revoit_rien(
    fake, monkeypatch, capsys, tmp_path, content
):
    _, r2, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r2["id"]), date=_seven_pm(2026, 9, 3))
    key = _key_of(_run(capsys)[1], "date de l'écriture")
    path = tmp_path / "revue.json"
    path.write_text(content(key), encoding="utf-8")
    code, out = _run_with(capsys, "--revue", str(path))
    assert code == 1, out
    assert "aucun constat n'a été tenu pour revu" in out
    assert "Notes à revoir avec l'avocat (1)" in out


def test_un_fichier_de_revue_introuvable_est_un_ecart(fake, monkeypatch, capsys, tmp_path):
    _september(fake, monkeypatch)
    code, out = _run_with(capsys, "--revue", str(tmp_path / "absent.json"))
    assert code == 1, out
    assert "fichier de revue introuvable" in out


def test_une_rectification_par_script_garde_l_instant_de_la_compensation(
    fake, monkeypatch, capsys
):
    """Le contrôle 6 lit ``updated_at`` ; une rectification hors modèle doit préserver l'instant de compensation antérieur."""
    r1, _, _ = _september(fake, monkeypatch)
    _set(fake, _tx(r1["id"]), updated_at=_at(9, 15), updated_via="script")
    code, out = _run(capsys)
    assert code == 1, out
    assert (f"(écriture {r1['id']}): compensée au 2026-09-02 APRÈS la clôture"
            in out)

    _set(fake, _tx(r1["id"]), revisions=[{
        "at": _at(9, 15), "via": "script", "motif": "bénéficiaire rectifié",
        "changes": {"counterparty": ["Client", "Me Jason Poirier Lavoie"]},
        "updated_at_before": _at(9, 2),
    }])
    code, out = _run(capsys)
    assert code == 0, out
