"""Invoice payment arithmetic (balance_of, payment_updates), status transitions, and strict invoice-number lookup."""

import itertools
import os
import sys
from datetime import date, datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import invoice as imod

UTC = timezone.utc


class _Snap:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _Ref:
    def __init__(self, store):
        self.store = store

    def get(self, transaction=None):
        return _Snap(self.store.get("doc"))

    def update(self, updates):
        """Chemin non transactionnel conservé pour détecter toute régression d'écriture hors transaction."""
        self.store.setdefault("applied", []).append(updates)
        self.store["doc"] = {**self.store["doc"], **updates}


class _Txn:
    """Records the update instead of writing — an aborted transaction must
    therefore leave `applied` empty, which is what the refusal tests check."""

    def __init__(self, store):
        self.store = store

    def update(self, ref, updates):
        self.store.setdefault("applied", []).append(updates)
        self.store["doc"] = {**self.store["doc"], **updates}


@pytest.fixture()
def store(monkeypatch):
    box: dict = {}

    # Use mock.patch.object instead of monkeypatch.setattr on MagicMock db (pytest #10644 deletes attributes on undo).
    with mock.patch.object(
        imod.db, "collection",
        lambda name: mock.Mock(document=lambda i: _Ref(box)),
    ), mock.patch.object(imod.db, "transaction", lambda: _Txn(box)):
        # firestore.transactional wraps the function; call it straight through.
        monkeypatch.setattr(imod.firestore, "transactional", lambda fn: fn)
        yield box


def _invoice(**over):
    doc = {
        "id": "inv1", "invoice_number": "2026-001-01", "status": "envoyée",
        "total": 287437, "retainer_applied": 0, "amount_due": 287437,
        "amount_paid": 0, "paid_date": None,
    }
    doc.update(over)
    return doc



def test_balance_is_derived_not_the_frozen_amount_due():
    """``amount_due`` remains frozen at issuance; live owing is always derived by ``balance_of``."""
    paid = _invoice(amount_paid=287437)
    assert paid["amount_due"] == 287437
    assert imod.balance_of(paid) == 0

    partial = _invoice(amount_paid=150000)
    assert imod.balance_of(partial) == 137437

    assert imod.balance_of(_invoice()) == 287437


def test_balance_accounts_for_a_retainer():
    inv = _invoice(total=287437, retainer_applied=100000, amount_due=187437,
                   amount_paid=87437)
    assert imod.balance_of(inv) == 100000



def test_partial_payment_leaves_the_invoice_open(store):
    store["doc"] = _invoice()
    updated, errors = imod.record_payment(
        "inv1", 150000, datetime(2026, 6, 15, tzinfo=UTC))
    assert errors == []
    assert updated["amount_paid"] == 150000
    assert updated["paid_date"] == datetime(2026, 6, 15, tzinfo=UTC)
    assert updated["status"] == "envoyée"
    assert imod.balance_of(updated) == 137437


def test_full_payment_flips_the_status(store):
    store["doc"] = _invoice()
    updated, errors = imod.record_payment(
        "inv1", 287437, datetime(2026, 7, 2, tzinfo=UTC))
    assert errors == []
    assert updated["status"] == "payée"
    assert imod.balance_of(updated) == 0


def test_a_late_invoice_can_also_be_paid(store):
    store["doc"] = _invoice(status="en_retard")
    updated, _ = imod.record_payment("inv1", 287437)
    assert updated["status"] == "payée"


def test_the_etag_and_updated_at_move_on_every_payment(store):
    store["doc"] = _invoice(etag="old")
    updated, _ = imod.record_payment("inv1", 1000)
    assert updated["etag"] != "old"
    assert updated["updated_at"] is not None



def test_correcting_a_payment_downward_undoes_the_flip(store):
    """Lowering a payment reverses ``record_payment``'s automatic ``payée`` flip since paid invoices disallow manual reopening."""
    store["doc"] = _invoice()
    imod.record_payment("inv1", 287437)
    assert store["doc"]["status"] == "payée"

    updated, errors = imod.record_payment("inv1", 150000)
    assert errors == []
    assert updated["status"] == "envoyée"
    assert imod.balance_of(updated) == 137437


def test_clearing_a_payment_entirely_also_clears_the_date(store):
    store["doc"] = _invoice()
    imod.record_payment("inv1", 287437, datetime(2026, 7, 2, tzinfo=UTC))
    updated, _ = imod.record_payment("inv1", 0)
    assert updated["amount_paid"] == 0
    assert updated["paid_date"] is None
    assert updated["status"] == "envoyée"


def test_a_hand_set_payee_status_is_never_undone(store):
    """Narrow undo preserves a hand-set ``payée`` status that has no recorded ledger payments."""
    store["doc"] = _invoice(status="payée", amount_paid=0)
    updated, errors = imod.record_payment("inv1", 150000)
    assert errors == []
    assert updated["status"] == "payée"
    assert updated["amount_paid"] == 150000



def _refused(store, *args, **kwargs):
    updated, errors = imod.record_payment(*args, **kwargs)
    assert updated is None
    assert errors and errors[0]
    assert not store.get("applied"), "a refused payment wrote to the document"
    return errors[0]


def test_a_payment_larger_than_the_balance_due_is_refused(store):
    store["doc"] = _invoice()
    assert "dépasser le solde dû" in _refused(store, "inv1", 400000)


def test_the_cap_is_the_balance_due_not_the_invoice_total(store):
    """Payment cap uses ``balance_of`` rather than invoice total when a retainer reduced ``amount_due``."""
    store["doc"] = _invoice(total=287437, retainer_applied=100000,
                            amount_due=187437)
    assert "dépasser le solde dû" in _refused(store, "inv1", 250000)
    updated, errors = imod.record_payment("inv1", 187437)
    assert errors == []
    assert imod.balance_of(updated) == 0
    assert updated["status"] == "payée"


def test_the_balance_can_never_go_negative(store):
    store["doc"] = _invoice(total=287437, retainer_applied=50000,
                            amount_due=237437)
    for amount in (0, 1, 100000, 237437):
        updated, errors = imod.record_payment("inv1", amount)
        assert errors == [], amount
        assert imod.balance_of(updated) >= 0, amount


def test_a_negative_payment_is_refused(store):
    store["doc"] = _invoice()
    assert "négatif" in _refused(store, "inv1", -1)


def test_a_non_numeric_payment_is_refused(store):
    store["doc"] = _invoice()
    assert "entier" in _refused(store, "inv1", "beaucoup")


def test_a_cancelled_invoice_refuses_payment(store):
    store["doc"] = _invoice(status="annulée")
    assert "annulée" in _refused(store, "inv1", 1000)


def test_a_draft_invoice_refuses_payment(store):
    store["doc"] = _invoice(status="brouillon")
    assert "brouillon" in _refused(store, "inv1", 1000)


def test_an_unknown_invoice_is_refused(store):
    store["doc"] = None
    assert "introuvable" in _refused(store, "nope", 1000)



def test_new_invoices_carry_the_payment_fields_unset():
    doc = imod._default_doc()
    assert doc["amount_paid"] == 0
    assert doc["paid_date"] is None


def test_existing_invoices_read_as_unpaid_without_a_backfill():
    legacy = {"id": "old", "total": 100000, "amount_due": 100000}
    assert imod.balance_of(legacy) == 100000



def test_la_table_des_transitions_est_une_doctrine_pas_un_detail():
    assert imod.STATUS_TRANSITIONS == {
        "brouillon": ("envoyée", "annulée"),
        "envoyée": ("en_retard", "annulée"),
        "en_retard": ("envoyée", "annulée"),
        "payée": ("envoyée",),
    }


def test_marquer_payee_a_la_main_est_refuse(store):
    store["doc"] = _invoice(status="envoyée")
    ok, err = imod.update_status("inv1", "payée")
    assert ok is False
    assert "registre d'administration" in err
    assert not store.get("applied"), "un refus a écrit"


def test_la_bascule_automatique_survit_au_retrait(store):
    """``record_payment`` writes ``payée`` directly inside its transaction despite omitting ``payée`` from manual transitions."""
    store["doc"] = _invoice()
    updated, errors = imod.record_payment("inv1", 287437)
    assert errors == []
    assert updated["status"] == "payée"


def test_une_payee_posee_a_la_main_se_rouvre(store):
    """Hand-set ``payée`` without ledger payments remains reopenable so encaissements can target it."""
    store["doc"] = _invoice(status="payée", amount_paid=0)
    ok, err = imod.update_status("inv1", "envoyée")
    assert ok is True and err == ""
    assert store["doc"]["status"] == "envoyée"


def test_une_payee_adossee_au_grand_livre_ne_se_rouvre_pas(store):
    """Ledger-backed ``payée`` hides manual reopen to keep ``payée -> envoyée -> annulée`` closed."""
    store["doc"] = _invoice(status="payée", amount_paid=287437)
    ok, err = imod.update_status("inv1", "envoyée")
    assert ok is False
    assert "Contre-passez" in err and "Administration" in err
    assert not store.get("applied"), "un refus a écrit"

_JOUR = date(2031, 3, 4)
_ECHUE = datetime(2031, 2, 3, tzinfo=UTC)
_A_VENIR = datetime(2031, 4, 3, tzinfo=UTC)


def test_available_transitions_est_la_seule_autorite():
    posee_a_la_main = _invoice(status="payée", amount_paid=0)
    adossee = _invoice(status="payée", amount_paid=287437)
    assert imod.available_transitions(posee_a_la_main, today=_JOUR) == ("envoyée",)
    assert imod.available_transitions(adossee, today=_JOUR) == ()
    assert imod.available_transitions(
        _invoice(status="envoyée", due_date=_ECHUE), today=_JOUR) == (
        "en_retard", "annulée")


def test_en_retard_garde_une_sortie_avant_l_echeance(store, monkeypatch):
    """Before its due date, an early ``en_retard`` mark stays reversible to ``envoyée``."""
    monkeypatch.setattr(imod, "today_mtl", lambda: _JOUR)
    store["doc"] = _invoice(status="en_retard", due_date=_A_VENIR)
    ok, err = imod.update_status("inv1", "envoyée")
    assert ok is True and err == ""


def test_le_chemin_payee_envoyee_annulee_reste_ferme_sur_une_facture_encaissee(store):
    store["doc"] = _invoice(status="payée", amount_paid=287437)
    assert "envoyée" not in imod.available_transitions(store["doc"], today=_JOUR)
    ok, _ = imod.void_invoice("inv1")
    assert ok is False

from tests._fake_firestore import install  # noqa: E402

PAID_ON = datetime(2026, 9, 15, tzinfo=UTC)

_DRAFT = ("Cette facture est encore un brouillon : envoyez-la avant "
          "d'y porter un encaissement.")
_VOIDED = "Cette facture est annulée : aucun encaissement ne peut y être porté."
_CAP = ("Le montant encaissé ne peut pas dépasser le solde dû (1000.00 $). "
        "Pour un trop-perçu, portez-le au fidéicommis plutôt qu'à la facture.")
_REDUCE = ("Une réduction d'encaissement ne peut pas dépasser le montant "
           "déjà encaissé sur la facture.")

_STATES = {
    "brouillon": {"status": "brouillon", "amount_paid": 0},
    "envoyée": {"status": "envoyée", "amount_paid": 0},
    "en_retard": {"status": "en_retard", "amount_paid": 0},
    "payée_main": {"status": "payée", "amount_paid": 0},
    "payée_inscrite": {"status": "payée", "amount_paid": 100000,
                       "paid_date": datetime(2026, 9, 1, tzinfo=UTC)},
    "annulée": {"status": "annulée", "amount_paid": 0},
}
_AMOUNTS = {"zéro": 0, "partiel": 40000, "solde_dû": 100000, "au_delà_du_dû": 110000}

# (state, amount) → the stored status after, or the exact refusal.
_EXPECTED = {
    ("brouillon", "zéro"): _DRAFT,
    ("brouillon", "partiel"): _DRAFT,
    ("brouillon", "solde_dû"): _DRAFT,
    ("brouillon", "au_delà_du_dû"): _DRAFT,
    ("envoyée", "zéro"): "envoyée",
    ("envoyée", "partiel"): "envoyée",
    ("envoyée", "solde_dû"): "payée",
    ("envoyée", "au_delà_du_dû"): _CAP,
    ("en_retard", "zéro"): "en_retard",
    ("en_retard", "partiel"): "en_retard",
    ("en_retard", "solde_dû"): "payée",
    ("en_retard", "au_delà_du_dû"): _CAP,
    ("payée_main", "zéro"): "payée",
    ("payée_main", "partiel"): "payée",
    ("payée_main", "solde_dû"): "payée",
    ("payée_main", "au_delà_du_dû"): _CAP,
    ("payée_inscrite", "zéro"): "envoyée",
    ("payée_inscrite", "partiel"): "envoyée",
    ("payée_inscrite", "solde_dû"): "payée",
    ("payée_inscrite", "au_delà_du_dû"): _CAP,
    ("annulée", "zéro"): _VOIDED,
    ("annulée", "partiel"): _VOIDED,
    ("annulée", "solde_dû"): _VOIDED,
    ("annulée", "au_delà_du_dû"): _VOIDED,
}

def _radiation(eid: str, amount: int) -> dict:
    return {"id": eid, "kind": "radiation",
            "date": datetime(2031, 3, 5, tzinfo=UTC), "amount": amount,
            "gst_amount": 0, "qst_amount": 0, "tax_claimed": False,
            "reason": "", "reverses_id": "",
            "credit_note_number": f"2031-NC{int(eid[1:]):03d}"}


def _cancelled(radiation: dict) -> list[dict]:
    figures = {k: v for k, v in radiation.items() if k != "credit_note_number"}
    return [radiation, {**figures, "id": f"cp-{radiation['id']}",
                        "kind": "contre_passation",
                        "date": datetime(2031, 3, 6, tzinfo=UTC),
                        "reverses_id": radiation["id"]}]


def _cap(cents: int) -> str:
    return (f"Le montant encaissé ne peut pas dépasser le solde dû "
            f"({cents / 100:.2f} $). Pour un trop-perçu, portez-le au "
            "fidéicommis plutôt qu'à la facture.")


_STATES.update({
    "payée_radiée": {"status": "payée", "amount_paid": 0,
                     "write_offs": [_radiation("r1", 100000)]},
    "payée_en_partie_radiée": {
        "status": "payée", "amount_paid": 40000,
        "paid_date": datetime(2026, 9, 1, tzinfo=UTC),
        "write_offs": [_radiation("r1", 60000)]},
    "en_retard_radiation_debout": {"status": "en_retard", "amount_paid": 0,
                                   "write_offs": [_radiation("r1", 60000)]},
    "en_retard_radiation_annulée": {
        "status": "en_retard", "amount_paid": 0,
        "write_offs": _cancelled(_radiation("r1", 100000))},
    "payée_inscrite_radiation_annulée": {
        "status": "payée", "amount_paid": 100000,
        "paid_date": datetime(2026, 9, 1, tzinfo=UTC),
        "write_offs": _cancelled(_radiation("r1", 100000))},
})
_EXPECTED.update({
    ("payée_radiée", "zéro"): "payée",
    ("payée_radiée", "partiel"): _cap(0),
    ("payée_radiée", "solde_dû"): _cap(0),
    ("payée_radiée", "au_delà_du_dû"): _cap(0),
    ("payée_en_partie_radiée", "zéro"): "en_retard",
    ("payée_en_partie_radiée", "partiel"): "payée",
    ("payée_en_partie_radiée", "solde_dû"): _cap(40000),
    ("payée_en_partie_radiée", "au_delà_du_dû"): _cap(40000),
    ("en_retard_radiation_debout", "zéro"): "en_retard",
    ("en_retard_radiation_debout", "partiel"): "payée",
    ("en_retard_radiation_debout", "solde_dû"): _cap(40000),
    ("en_retard_radiation_debout", "au_delà_du_dû"): _cap(40000),
    ("en_retard_radiation_annulée", "zéro"): "en_retard",
    ("en_retard_radiation_annulée", "partiel"): "en_retard",
    ("en_retard_radiation_annulée", "solde_dû"): "payée",
    ("en_retard_radiation_annulée", "au_delà_du_dû"): _CAP,
    ("payée_inscrite_radiation_annulée", "zéro"): "en_retard",
    ("payée_inscrite_radiation_annulée", "partiel"): "en_retard",
    ("payée_inscrite_radiation_annulée", "solde_dû"): "payée",
    ("payée_inscrite_radiation_annulée", "au_delà_du_dû"): _CAP,
})

_MATRIX = sorted(_EXPECTED)
_STAMP_KEYS = {"etag", "updated_at", "updated_via", "mcp_updated_at"}


def test_the_matrix_covers_every_state_and_amount():
    assert set(_EXPECTED) == set(itertools.product(_STATES, _AMOUNTS))


def test_a_reduction_on_a_payee_settled_partly_by_a_radiation_reopens_en_retard():
    updates = imod.payment_updates(
        _seeded("payée_en_partie_radiée"), 0, None,
        now=datetime(2026, 9, 20, tzinfo=UTC), reducing=True)
    assert updates["status"] == "en_retard" and updates["amount_paid"] == 0


def test_a_malformed_write_off_array_raises_never_a_cap_that_ignores_it():
    invoice = {**_seeded("envoyée"), "write_offs": [{"kind": "radiation"}]}
    with pytest.raises(imod.WriteOffsUnreadable):
        imod.payment_updates(invoice, 40000, PAID_ON,
                             now=datetime(2026, 9, 20, tzinfo=UTC))


def _seeded(state: str) -> dict:
    doc = {
        "id": "inv1", "invoice_number": "2026-F031", "dossier_id": "dos1",
        "total": 120000, "retainer_applied": 20000, "amount_due": 100000,
        "paid_date": None, "etag": "e0",
        "updated_at": datetime(2026, 9, 1, tzinfo=UTC),
    }
    doc.update(_STATES[state])
    return doc


@pytest.fixture
def real_store(monkeypatch):
    return install(monkeypatch, imod)


def _is_refusal(expected: str) -> bool:
    return expected not in ("envoyée", "en_retard", "payée")


def _core(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k not in _STAMP_KEYS}


@pytest.mark.parametrize("state, amount_key", _MATRIX)
def test_record_payment_matrice_sur_le_vrai_magasin(real_store, state, amount_key):
    seed = _seeded(state)
    real_store.seed("invoices/inv1", seed)
    amount = _AMOUNTS[amount_key]
    expected = _EXPECTED[(state, amount_key)]

    updated, errors = imod.record_payment("inv1", amount, PAID_ON)
    stored = real_store.peek("invoices/inv1")

    if _is_refusal(expected):
        assert (updated, errors) == (None, [expected])
        assert stored == seed
        assert [c for c in real_store.commits if c.ops] == []
        return
    assert errors == []
    assert stored["status"] == expected
    assert stored["amount_paid"] == amount
    assert stored["paid_date"] == (PAID_ON if amount > 0 else None)
    assert stored["etag"] != "e0" and stored["updated_at"] > seed["updated_at"]
    moved = {k for k in stored if stored[k] != seed.get(k)}
    assert moved <= {"amount_paid", "paid_date", "status"} | _STAMP_KEYS
    assert _core(updated) == _core(stored)


@pytest.mark.parametrize("state, amount_key", _MATRIX)
def test_payment_updates_suit_la_meme_table_sans_toucher_au_magasin(
    real_store, state, amount_key
):
    invoice = _seeded(state)
    before = dict(invoice)
    now = datetime(2026, 9, 20, 14, tzinfo=UTC)
    amount = _AMOUNTS[amount_key]
    expected = _EXPECTED[(state, amount_key)]

    if _is_refusal(expected):
        with pytest.raises(imod.PaymentRefused) as refusal:
            imod.payment_updates(invoice, amount, PAID_ON, now=now)
        assert str(refusal.value) == expected
    else:
        updates = imod.payment_updates(invoice, amount, PAID_ON, now=now)
        assert updates.get("status", invoice["status"]) == expected
        assert updates["amount_paid"] == amount
        assert updates["paid_date"] == (PAID_ON if amount > 0 else None)
        assert updates["updated_at"] == now
        assert updates["etag"] and updates["etag"] != "e0"
        assert set(updates) <= {"amount_paid", "paid_date", "status"} | _STAMP_KEYS
    assert invoice == before
    assert real_store.reads == [] and real_store.commits == []


@pytest.mark.parametrize(
    "state, amount_key",
    [key for key in _MATRIX if not _is_refusal(_EXPECTED[key])],
)
def test_record_payment_ecrit_exactement_ce_que_payment_updates_calcule(
    real_store, state, amount_key
):
    seed = _seeded(state)
    real_store.seed("invoices/inv1", seed)
    amount = _AMOUNTS[amount_key]
    imod.record_payment("inv1", amount, PAID_ON)
    computed = imod.payment_updates(
        seed, amount, PAID_ON, now=datetime(2026, 9, 20, tzinfo=UTC))
    assert _core(real_store.peek("invoices/inv1")) == _core({**seed, **computed})


def test_une_reduction_sur_une_facture_annulee_passe_et_laisse_son_statut():
    """``reducing=True`` lets a reversed encaissement adjust an ``annulée`` invoice without altering its status."""
    invoice = {**_seeded("annulée"), "amount_paid": 40000,
               "paid_date": datetime(2026, 9, 1, tzinfo=UTC)}
    now = datetime(2026, 9, 20, tzinfo=UTC)
    updates = imod.payment_updates(invoice, 0, invoice["paid_date"],
                                   now=now, reducing=True)
    assert updates["amount_paid"] == 0 and updates["paid_date"] is None
    assert "status" not in updates
    updates = imod.payment_updates(invoice, 10000, invoice["paid_date"],
                                   now=now, reducing=True)
    assert updates["amount_paid"] == 10000
    assert updates["paid_date"] == invoice["paid_date"]
    assert "status" not in updates
    with pytest.raises(imod.PaymentRefused) as refusal:
        imod.payment_updates(invoice, 10000, invoice["paid_date"], now=now)
    assert str(refusal.value) == _VOIDED


def test_une_reduction_n_augmente_jamais_l_encaisse_ni_n_ouvre_un_brouillon():
    now = datetime(2026, 9, 20, tzinfo=UTC)
    voided = {**_seeded("annulée"), "amount_paid": 40000}
    with pytest.raises(imod.PaymentRefused) as refusal:
        imod.payment_updates(voided, 50000, None, now=now, reducing=True)
    assert str(refusal.value) == _REDUCE
    with pytest.raises(imod.PaymentRefused) as refusal:
        imod.payment_updates(_seeded("brouillon"), 0, None, now=now, reducing=True)
    assert str(refusal.value) == _DRAFT


def test_une_reduction_d_une_payee_inscrite_defait_la_bascule():
    updates = imod.payment_updates(
        _seeded("payée_inscrite"), 60000, PAID_ON,
        now=datetime(2026, 9, 20, tzinfo=UTC), reducing=True)
    assert updates["status"] == "envoyée" and updates["amount_paid"] == 60000


@pytest.mark.parametrize("bad", [True, 12.5, "40000", None, -1])
def test_payment_updates_refuse_ce_qui_n_est_pas_des_cents_positifs(bad):
    """``payment_updates`` validates integer cents rather than truncating caller inputs."""
    with pytest.raises(imod.PaymentRefused):
        imod.payment_updates(_seeded("envoyée"), bad, None,
                             now=datetime(2026, 9, 20, tzinfo=UTC))



def test_get_invoices_by_number_rend_chaque_correspondance(real_store):
    real_store.seed("invoices/a", {"id": "a", "invoice_number": "2026-F031",
                                   "dossier_id": "dos1"})
    real_store.seed("invoices/b", {"id": "b", "invoice_number": "2026-F031",
                                   "dossier_id": "dos2"})
    real_store.seed("invoices/c", {"id": "c", "invoice_number": "2026-F032",
                                   "dossier_id": "dos1"})
    found = imod.get_invoices_by_number("  2026-F031 ")
    assert sorted(i["id"] for i in found) == ["a", "b"]
    assert imod.get_invoices_by_number("2026-F099") == []


def test_get_invoices_by_number_prend_l_id_du_document(real_store):
    real_store.seed("invoices/vrai", {"invoice_number": "2026-F040"})
    assert imod.get_invoices_by_number("2026-F040")[0]["id"] == "vrai"


def test_get_invoices_by_number_vide_ne_lit_rien(real_store):
    assert imod.get_invoices_by_number("") == []
    assert imod.get_invoices_by_number("   ") == []
    assert imod.get_invoices_by_number(None) == []
    assert real_store.reads == []


def test_get_invoices_by_number_propage_une_panne_de_lecture(real_store, monkeypatch):
    real_store.seed("invoices/a", {"id": "a", "invoice_number": "2026-F031",
                                   "dossier_id": "dos1"})

    def _boom(*_a, **_kw):
        raise RuntimeError("firestore indisponible")

    monkeypatch.setattr(real_store._fake_server, "run_query", _boom)
    with pytest.raises(RuntimeError):
        imod.get_invoices_by_number("2026-F031")
    assert imod.list_invoices(dossier_id="dos1") == []



def test_record_payment_ne_lit_la_facture_que_dans_sa_transaction(real_store):
    real_store.seed("invoices/inv1", _seeded("envoyée"))
    imod.record_payment("inv1", 40000, PAID_ON)
    assert real_store.reads_outside_transactions() == []
    assert any(r.transactional and "invoices/inv1" in r.paths for r in real_store.reads)


def test_une_annulation_validee_pendant_l_encaissement_le_fait_refuser(real_store):
    seed = _seeded("envoyée")
    real_store.seed("invoices/inv1", seed)
    fired = []

    def concurrent_void(info):
        if not fired and ("update", "invoices/inv1") in info.ops:
            fired.append(info.index)
            real_store.external_write(
                "invoices/inv1", {**seed, "status": "annulée", "etag": "void"})

    remove = real_store.add_commit_hook(concurrent_void)
    try:
        updated, errors = imod.record_payment("inv1", 100000, PAID_ON)
    finally:
        remove()
    assert fired, "the concurrent void must have raced the commit"
    assert (updated, errors) == (None, [_VOIDED])
    stored = real_store.peek("invoices/inv1")
    assert stored["status"] == "annulée"
    assert stored["amount_paid"] == 0 and stored["etag"] == "void"
    reads = [r for r in real_store.reads if "invoices/inv1" in r.paths]
    assert len(reads) == 2 and all(r.transactional for r in reads)
