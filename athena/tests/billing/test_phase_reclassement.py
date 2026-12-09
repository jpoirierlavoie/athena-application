"""Reclassement partiel de phase sur entrées facturées : forme update(), mur invoiced, validation et idempotence."""

import os
import sys
from datetime import datetime, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import mcp.handlers as handlers
    import mcp.tools as tools
    import mcp.write_support as write_support
    from models import expense as expense_model
    from models import time_entry as time_entry_model

from tests._fake_firestore import install as install_fake  # noqa: E402

UTC = timezone.utc
DT = datetime(2026, 3, 4, tzinfo=UTC)
SEEDED = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)



class _Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _DocRef:
    def __init__(self, store, coll, doc_id):
        self._store = store
        self._coll = coll
        self.id = doc_id

    def get(self):
        return _Snap(self.id, self._store[self._coll].get(self.id))

    def set(self, data):
        self._store["_sets"].append((self._coll, self.id, dict(data)))
        self._store[self._coll][self.id] = dict(data)

    def update(self, data):
        self._store["_updates"].append((self._coll, self.id, dict(data)))
        self._store[self._coll][self.id].update(data)


class _Coll:
    def __init__(self, store, coll):
        self._store = store
        self._coll = coll

    def document(self, doc_id):
        return _DocRef(self._store, self._coll, doc_id)


class _DB:
    def __init__(self, store):
        self._store = store
        self.get_all_raises = False

    def collection(self, name):
        self._store.setdefault(name, {})
        return _Coll(self._store, name)

    def get_all(self, refs):
        if self.get_all_raises:
            raise RuntimeError("firestore unavailable")
        return [r.get() for r in refs]


def _time_seed(**over) -> dict:
    doc = {
        "id": "e1", "dossier_id": "d1", "dossier_file_number": "2025-001",
        "dossier_title": "Tremblay c. Lavoie", "date": DT,
        "description": "Rédaction de la défense", "hours": 1.5,
        "rate": 30000, "amount": 45000, "billable": True,
        "invoiced": True, "invoice_id": "i1", "phase": "", "sous_phase": "",
        "legacy_ref": "", "created_at": SEEDED, "updated_at": SEEDED,
        "etag": "etag-0",
    }
    doc.update(over)
    return doc


def _expense_seed(**over) -> dict:
    doc = {
        "id": "x1", "dossier_id": "d1", "dossier_file_number": "2025-001",
        "dossier_title": "Tremblay c. Lavoie", "date": DT,
        "description": "Timbre judiciaire", "category": "timbre_judiciaire",
        "amount": 5000, "taxable": True, "invoiced": True, "invoice_id": "i1",
        "receipt_document_id": None, "phase": "", "sous_phase": "",
        "legacy_ref": "", "created_at": SEEDED, "updated_at": SEEDED,
        "etag": "etag-0",
    }
    doc.update(over)
    return doc


@pytest.fixture
def db(monkeypatch):
    store = {"timeentries": {}, "expenses": {}, "_sets": [], "_updates": []}
    fake = _DB(store)
    monkeypatch.setattr(time_entry_model, "db", fake)
    monkeypatch.setattr(expense_model, "db", fake)
    store["timeentries"]["e1"] = _time_seed()
    store["expenses"]["x1"] = _expense_seed()
    fake.store = store
    return fake

_KINDS = {
    "time_entry": {
        "collection": "timeentries", "row_id": "e1", "id_key": "time_entry_id",
        "setter": lambda: time_entry_model.set_time_entry_phase,
        "bulk": lambda: time_entry_model.get_time_entries_bulk,
        "seed": _time_seed,
    },
    "expense": {
        "collection": "expenses", "row_id": "x1", "id_key": "expense_id",
        "setter": lambda: expense_model.set_expense_phase,
        "bulk": lambda: expense_model.get_expenses_bulk,
        "seed": _expense_seed,
    },
}
_BOTH = pytest.mark.parametrize("kind", list(_KINDS), ids=list(_KINDS))

_PHASE_WRITE_KEYS = {"phase", "sous_phase", "updated_at", "etag", "updated_via"}
_BILLING_KEYS = {"hours", "rate", "amount", "billable", "taxable", "invoiced",
               "invoice_id", "description", "date"}


@_BOTH
def test_l_ecriture_ne_porte_que_la_paire_et_son_tampon(db, kind):
    """L'écriture reste un ``update()`` partiel de ``phase``/``sous_phase`` et du tampon, excluant tout montant."""
    cfg = _KINDS[kind]
    doc, errors, changed = cfg["setter"]()(cfg["row_id"], "INT", "INT-01")

    assert errors == [] and changed is True
    assert doc["phase"] == "INT" and doc["sous_phase"] == "INT-01"
    assert len(db.store["_updates"]) == 1
    _, doc_id, payload = db.store["_updates"][0]
    assert doc_id == cfg["row_id"]
    assert set(payload) == _PHASE_WRITE_KEYS
    assert not set(payload) & _BILLING_KEYS
    assert payload["updated_via"] == "script"
    assert doc["etag"] == payload["etag"]
    assert db.store["_sets"] == []


@_BOTH
def test_sous_le_connecteur_l_ecriture_gagne_mcp_updated_at_et_rien_d_autre(
    db, kind,
):
    from models import provenance

    cfg = _KINDS[kind]
    with provenance.writing_via("mcp", tool="set_time_entry_phase"):
        _, errors, changed = cfg["setter"]()(cfg["row_id"], "INT", "INT-01")

    assert errors == [] and changed is True
    _, _, payload = db.store["_updates"][0]
    assert set(payload) == _PHASE_WRITE_KEYS | {"mcp_updated_at"}
    assert not set(payload) & _BILLING_KEYS
    assert payload["updated_via"] == "mcp"
    assert payload["mcp_updated_at"] == payload["updated_at"]


@_BOTH
def test_une_ligne_facturee_se_reclasse_sans_qu_aucun_chiffre_ne_bouge(db, kind):
    cfg = _KINDS[kind]
    before = dict(db.store[cfg["collection"]][cfg["row_id"]])
    assert before["invoiced"] is True

    _, errors, changed = cfg["setter"]()(cfg["row_id"], "", "AUD-02")
    assert errors == [] and changed is True

    after = db.store[cfg["collection"]][cfg["row_id"]]
    assert after["phase"] == "AUD" and after["sous_phase"] == "AUD-02"
    moved = _PHASE_WRITE_KEYS
    for key, value in before.items():
        if key not in moved:
            assert after[key] == value, key
    assert after["etag"] != before["etag"]



def test_update_time_entry_refuse_toujours_une_entree_facturee(real):
    """``update_time_entry`` continue de refuser toute entrée facturée pour garantir ``invoiced: false``."""
    before = real.peek("timeentries/e1")
    doc, errors = time_entry_model.update_time_entry("e1", {"hours": 2.0})
    assert doc is None
    assert errors == ["Impossible de modifier une entrée déjà facturée."]
    assert real.peek("timeentries/e1") == before and real.commits == []


def test_update_expense_refuse_toujours_un_debourse_facture(real):
    before = real.peek("expenses/x1")
    doc, errors = expense_model.update_expense("x1", {"amount": 9999})
    assert doc is None
    assert errors == ["Impossible de modifier une dépense déjà facturée."]
    assert real.peek("expenses/x1") == before and real.commits == []


@_BOTH
def test_le_gestionnaire_n_emprunte_jamais_l_ecrivain_large(db, monkeypatch, kind):
    def _boom(*a, **k):
        raise AssertionError("update_* ne doit jamais être appelé ici")

    monkeypatch.setattr(time_entry_model, "update_time_entry", _boom)
    monkeypatch.setattr(expense_model, "update_expense", _boom)
    cfg = _KINDS[kind]
    _, errors, changed = cfg["setter"]()(cfg["row_id"], "PRE", "PRE-02")
    assert errors == [] and changed is True



@_BOTH
def test_le_meme_code_deux_fois_n_ecrit_rien_la_seconde(db, kind):
    """Une réassignation identique est sans écriture afin d'éviter un faux ``updated_at``."""
    cfg = _KINDS[kind]
    cfg["setter"]()(cfg["row_id"], "CTS", "CTS-02")
    stamped = dict(db.store[cfg["collection"]][cfg["row_id"]])
    db.store["_updates"].clear()

    doc, errors, changed = cfg["setter"]()(cfg["row_id"], "CTS", "CTS-02")
    assert errors == [] and changed is False
    assert db.store["_updates"] == []
    after = db.store[cfg["collection"]][cfg["row_id"]]
    assert after["updated_at"] == stamped["updated_at"]
    assert after["etag"] == stamped["etag"]
    assert doc["sous_phase"] == "CTS-02"


@_BOTH
def test_une_phase_seule_impute_au_00(db, kind):
    cfg = _KINDS[kind]
    doc, errors, _ = cfg["setter"]()(cfg["row_id"], "MEE", "")
    assert errors == []
    assert (doc["phase"], doc["sous_phase"]) == ("MEE", "MEE-00")


@_BOTH
def test_un_sous_code_seul_deduit_sa_phase(db, kind):
    cfg = _KINDS[kind]
    doc, errors, _ = cfg["setter"]()(cfg["row_id"], "", "EXP-03")
    assert errors == []
    assert (doc["phase"], doc["sous_phase"]) == ("EXP", "EXP-03")



@_BOTH
@pytest.mark.parametrize(
    "phase,sous,fragment",
    [
        ("INS", "CTS-02", "n'appartient pas"),
        ("", "XXX-99", "Sous-phase invalide"),
        ("ZZZ", "", "Phase invalide"),
        ("", "", "phase du litige est requise"),
    ],
    ids=["couple-contradictoire", "sous-code-inconnu", "phase-inconnue",
         "aucun-code"],
)
def test_un_couple_invalide_est_refuse_sans_rien_ecrire(
    db, kind, phase, sous, fragment
):
    cfg = _KINDS[kind]
    doc, errors, changed = cfg["setter"]()(cfg["row_id"], phase, sous)
    assert doc is None and changed is False
    assert any(fragment in e for e in errors), errors
    assert db.store["_updates"] == [] and db.store["_sets"] == []


@_BOTH
def test_un_id_inconnu_est_refuse(db, kind):
    cfg = _KINDS[kind]
    doc, errors, changed = cfg["setter"]()("absent", "PRE", "PRE-01")
    assert doc is None and changed is False and errors
    assert db.store["_updates"] == []



@_BOTH
def test_le_lecteur_en_lot_propage_une_panne(db, kind):
    """Le lecteur en lot propage les pannes pour ne pas déclarer à tort les lignes introuvables."""
    cfg = _KINDS[kind]
    db.get_all_raises = True
    with pytest.raises(Exception):
        cfg["bulk"]()([cfg["row_id"]])


@_BOTH
def test_le_lecteur_en_lot_rend_ce_qui_existe(db, kind):
    cfg = _KINDS[kind]
    got = cfg["bulk"]()([cfg["row_id"], "absent", cfg["row_id"]])
    assert set(got) == {cfg["row_id"]}
    assert cfg["bulk"]()([]) == {}



@pytest.fixture
def real(monkeypatch):
    fake = install_fake(monkeypatch, time_entry_model, expense_model)
    fake.seed("timeentries/e1", _time_seed())
    fake.seed("expenses/x1", _expense_seed())
    fake.reset_logs()
    return fake


def _row_commits(fake, collection="timeentries"):
    return [c for c in fake.commits
            if any(p.startswith(f"{collection}/") for _k, p in c.ops)]


def test_l_outil_simple_reclasse_une_entree_facturee(real):
    payload = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "sous_phase": "INT-02"}]}
    )
    row = payload["results"][0]
    assert row["outcome"] == "applied"
    assert row["invoiced"] is True
    assert row["sous_phase"] == "INT-02"
    assert row["phase_label"] == "Introduction de l'instance"
    stored = real.peek("timeentries/e1")
    assert stored["sous_phase"] == "INT-02"
    assert stored["amount"] == 45000
    assert stored["hours"] == 1.5
    assert stored["etag"] != "etag-0"
    (commit,) = _row_commits(real)
    assert commit.transaction is not None
    assert commit.ops == (("update", "timeentries/e1"),)


def test_l_outil_simple_annonce_le_non_changement(real):
    handlers.set_expense_phase_bulk(
        {"entries": [{"expense_id": "x1", "phase": "PRE"}]}
    )
    real.reset_logs()
    payload = handlers.set_expense_phase_bulk(
        {"entries": [{"expense_id": "x1", "phase": "PRE"}]}
    )
    assert payload["unchanged"] == 1
    assert payload["results"][0]["outcome"] == "unchanged"
    assert _row_commits(real, "expenses") == []


def test_l_outil_simple_leve_sur_un_refus(real):
    r1 = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "absent", "phase": "PRE"}]}
    )
    assert r1["refused"] == 1 and "introuvable" in r1["results"][0]["reason"]
    r2 = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "phase": "INS", "sous_phase": "CTS-02"}]}
    )
    assert r2["refused"] == 1 and "n'appartient pas" in r2["results"][0]["reason"]
    r3 = handlers.set_time_entry_phase_bulk({"entries": [{"time_entry_id": "e1"}]})
    assert r3["refused"] == 1 and "Aucun code de phase" in r3["results"][0]["reason"]
    assert real.commits == []


def test_l_outil_simple_refuse_un_etag_perime_et_n_ecrit_rien(real):
    real_bulk = time_entry_model.get_time_entries_bulk

    def racing(ids):
        rows = real_bulk(ids)
        real.external_write("timeentries/e1", {
            **real.peek("timeentries/e1"), "etag": "une-autre-version"})
        return rows

    with mock.patch.object(time_entry_model, "get_time_entries_bulk", racing):
        payload = handlers.set_time_entry_phase_bulk(
            {"entries": [{"time_entry_id": "e1", "sous_phase": "INT-02"}]}
        )
    assert payload["refused"] == 1
    assert payload["results"][0]["outcome"] == "refused"
    assert real.peek("timeentries/e1")["sous_phase"] == ""
    assert _row_commits(real) == []


def test_l_outil_simple_accepte_l_etag_courant_puis_celui_qu_il_rend(real):
    first = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "sous_phase": "INT-02"}]}
    )
    assert first["results"][0]["outcome"] == "applied"
    second = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "sous_phase": "AUD-01"}]}
    )
    assert second["results"][0]["outcome"] == "applied"
    assert real.peek("timeentries/e1")["sous_phase"] == "AUD-01"


def test_un_code_deja_porte_repond_inchange_meme_sur_un_etag_perime(real):
    """Un code déjà présent répond inchangé même avec un ``expected_etag`` périmé pour garantir l'idempotence."""
    handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "sous_phase": "INT-02"}]}
    )
    real.reset_logs()
    payload = handlers.set_time_entry_phase_bulk(
        {"entries": [{"time_entry_id": "e1", "sous_phase": "INT-02"}]}
    )
    assert payload["results"][0]["outcome"] == "unchanged"
    assert real.commits == []



@pytest.fixture
def many(real):
    for i in range(2, 6):
        real.seed(f"timeentries/e{i}", _time_seed(
            id=f"e{i}", phase="CTS" if i == 5 else "",
            sous_phase="CTS-02" if i == 5 else "",
            etag=f"etag-{i}",
        ))
    real.reset_logs()
    return real


def test_le_lot_rend_une_ligne_par_demande_DANS_L_ORDRE(many):
    demandes = [
        {"time_entry_id": "e3", "sous_phase": "AUD-01"},
        {"time_entry_id": "absent", "sous_phase": "PRE-01"},
        {"time_entry_id": "e5", "sous_phase": "CTS-02"},
        {"time_entry_id": "e2", "phase": "INS"},
    ]
    payload = handlers.set_time_entry_phase_bulk({"entries": demandes})

    assert [r["id"] for r in payload["results"]] == [
        "e3", "absent", "e5", "e2"
    ]
    assert [r["outcome"] for r in payload["results"]] == [
        "applied", "refused", "unchanged", "applied"
    ]
    assert payload["requested"] == 4
    assert (payload["applied"], payload["unchanged"], payload["refused"]) == (
        2, 1, 1
    )
    assert (
        payload["applied"] + payload["unchanged"] + payload["refused"]
        == payload["requested"]
    )


def test_une_ligne_refusee_n_arrete_pas_ses_voisines(many):
    payload = handlers.set_time_entry_phase_bulk({"entries": [
        {"time_entry_id": "e2", "sous_phase": "PRE-01"},
        {"time_entry_id": "e3", "phase": "INS", "sous_phase": "CTS-02"},
        {"time_entry_id": "e4", "sous_phase": "PRE-01"},
    ]})
    assert [r["outcome"] for r in payload["results"]] == [
        "applied", "refused", "applied"
    ]
    assert many.peek("timeentries/e2")["sous_phase"] == "PRE-01"
    assert many.peek("timeentries/e4")["sous_phase"] == "PRE-01"
    assert many.peek("timeentries/e3")["sous_phase"] == ""


def test_une_ligne_ecrite_par_un_autre_pendant_le_lot_est_refusee_seule(
    many, monkeypatch,
):
    """Chaque ligne d'un lot compare sa version lue en transaction afin d'isoler les conflits concurrents."""
    real_bulk = time_entry_model.get_time_entries_bulk

    def racing(ids):
        rows = real_bulk(ids)
        many.external_write("timeentries/e3", {
            **many.peek("timeentries/e3"), "phase": "AUD",
            "sous_phase": "AUD-02", "etag": "etag-rival"})
        return rows

    monkeypatch.setattr(time_entry_model, "get_time_entries_bulk", racing)
    payload = handlers.set_time_entry_phase_bulk({"entries": [
        {"time_entry_id": "e2", "sous_phase": "PRE-01"},
        {"time_entry_id": "e3", "sous_phase": "PRE-01"},
    ]})
    assert [r["outcome"] for r in payload["results"]] == ["applied", "refused"]
    reason = payload["results"][1]["reason"]
    assert reason.startswith("Cette entrée de temps a été modifiée")
    # Batch items omit expected_etag; conflict messages direct caller to re-read.
    assert "etag" not in reason
    assert "renvoyez la ligne" in reason and "Cette ligne n'a pas été écrite" in reason
    assert "Rien n'a été écrit" not in reason
    assert many.peek("timeentries/e2")["sous_phase"] == "PRE-01"
    rival = many.peek("timeentries/e3")
    assert rival["sous_phase"] == "AUD-02" and rival["etag"] == "etag-rival"


def test_une_ligne_refusee_n_invente_aucun_fait_sur_elle(many):
    payload = handlers.set_time_entry_phase_bulk({"entries": [
        {"time_entry_id": "absent", "sous_phase": "PRE-01"},
    ]})
    row = payload["results"][0]
    assert row["outcome"] == "refused" and row["reason"]
    # Return null rather than a default when the row was not read.
    assert row["dossier_id"] is None and row["invoiced"] is None


def test_un_id_en_double_refuse_TOUT_le_lot(many):
    with pytest.raises(tools.ToolArgumentError, match="figure deux fois"):
        handlers.set_time_entry_phase_bulk({"entries": [
            {"time_entry_id": "e2", "sous_phase": "PRE-01"},
            {"time_entry_id": "e3", "sous_phase": "AUD-01"},
            {"time_entry_id": "e2", "sous_phase": "INS-01"},
        ]})
    assert many.commits == []


def test_le_plafond_et_le_lot_vide_sont_refuses(many):
    trop = [{"time_entry_id": f"e{i}", "phase": "PRE"}
            for i in range(tools.PHASE_BULK_MAX + 1)]
    with pytest.raises(tools.ToolArgumentError, match="plafonné"):
        handlers.set_time_entry_phase_bulk({"entries": trop})
    with pytest.raises(tools.ToolArgumentError, match="au moins une ligne"):
        handlers.set_time_entry_phase_bulk({"entries": []})
    assert many.commits == []


def test_le_lot_n_altere_aucun_chiffre(many):
    avant = many.peek_collection("timeentries")
    payload = handlers.set_time_entry_phase_bulk({"entries": [
        {"time_entry_id": i, "sous_phase": "JUG-01"} for i in avant
    ]})
    assert payload["applied"] == len(avant) == 5
    for i, before in avant.items():
        after = many.peek(f"timeentries/{i}")
        assert after["sous_phase"] == "JUG-01"
        for key in ("hours", "rate", "amount", "description", "billable",
                    "invoiced", "invoice_id", "date", "dossier_id"):
            assert after[key] == before[key], (i, key)



def test_les_quatre_familles_de_refus_coexistent_dans_un_lot(many):
    """Le gestionnaire valide chaque couple indépendamment du schéma JSON pour produire un rapport ligne par ligne."""
    payload = handlers.set_time_entry_phase_bulk({"entries": [
        {"time_entry_id": "absent", "sous_phase": "PRE-01"},
        {"time_entry_id": "e2", "phase": "INS", "sous_phase": "CTS-02"},
        {"time_entry_id": "e3"},
        {"time_entry_id": "e4", "sous_phase": "XXX-99"},
    ]})
    assert payload["refused"] == 4
    assert [r["outcome"] for r in payload["results"]] == ["refused"] * 4
    assert "Sous-phase invalide" in payload["results"][3]["reason"]
    assert many.peek("timeentries/e4")["sous_phase"] == ""
    assert many.commits == []



def test_la_meme_cle_rejoue_le_rapport_sans_reecrire(many, monkeypatch):
    install_fake(monkeypatch, write_support, fake=many)
    args = {"entries": [{"time_entry_id": "e2", "sous_phase": "AUD-01"}],
            "idempotency_key": "reclassement-2025-001-01"}

    first = handlers.set_time_entry_phase_bulk(dict(args))
    assert first["applied"] == 1 and first["idempotent_replay"] is False
    many.reset_logs()

    again = handlers.set_time_entry_phase_bulk(dict(args))
    assert again["idempotent_replay"] is True
    assert again["results"] == first["results"]
    assert _row_commits(many) == []
