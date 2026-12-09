"""Sémantique des dates KYC (présence ⇔ décidé), provenance (« juriste » | « mcp ») et vocabulaire utils/kyc."""

import os
import sys
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from models import partie as pm  # noqa: E402

ANCIEN = datetime(2026, 6, 19, 14, 51, tzinfo=timezone.utc)


def _partie(**over) -> dict:
    base = pm._default_doc()
    base.update({
        "id": "p1", "type": "individual", "contact_role": "client",
        "first_name": "Marco", "last_name": "Andreoli",
    })
    base.update(over)
    return base


def _maj(monkeypatch, stocke: dict, data: dict, source: str = "juriste") -> dict:
    """Run update_partie against a stubbed store; return the written doc."""
    monkeypatch.setattr(pm, "get_partie", lambda pid: dict(stocke))
    # update_partie reads strictly.
    monkeypatch.setattr(pm, "get_partie_strict", lambda pid: dict(stocke))
    ecrit: dict = {}

    class _Doc:
        def set(self, payload):
            ecrit.update(payload)

    class _Col:
        def document(self, _pid):
            return _Doc()

    monkeypatch.setattr(pm, "db", mock.Mock(collection=lambda _n: _Col()))
    _, erreurs = pm.update_partie("p1", data, kyc_source=source)
    assert erreurs == []
    return ecrit


def test_transition_vers_verifie_estampille(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="non_vérifié", identity_verified_date=None),
        {"identity_verified": "vérifié"},
    )
    assert ecrit["identity_verified_date"] is not None
    assert ecrit["identity_verified_date"] != ANCIEN

def test_transition_vers_identifie_estampille(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="non_vérifié"),
        {"identity_verified": "identifié"},
    )
    assert ecrit["identity_verified"] == "identifié"
    assert ecrit["identity_verified_date"] is not None

def test_retrogradation_efface_la_date(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="vérifié", identity_verified_date=ANCIEN),
        {"identity_verified": "non_vérifié"},
    )
    assert ecrit["identity_verified"] == "non_vérifié"
    assert ecrit["identity_verified_date"] is None

def test_meme_statut_ne_reestampille_pas(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="vérifié", identity_verified_date=ANCIEN),
        {"identity_verified": "vérifié", "email": "a@b.ca"},
    )
    assert ecrit["identity_verified_date"] == ANCIEN

def test_conflit_detecte_est_une_decision(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(conflict_check="non_vérifié", conflict_check_date=None),
        {"conflict_check": "conflit_détecté"},
    )
    assert ecrit["conflict_check_date"] is not None


def test_retrogradation_du_controle_efface_aussi(monkeypatch):
    ecrit = _maj(
        monkeypatch,
        _partie(conflict_check="vérifié", conflict_check_date=ANCIEN),
        {"conflict_check": "non_vérifié"},
    )
    assert ecrit["conflict_check_date"] is None


def test_mise_a_jour_partielle_ne_touche_pas_les_dates(monkeypatch):
    """Une clé absente ne touche ni les dates KYC ni les notes existantes."""
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="vérifié", identity_verified_date=ANCIEN,
                conflict_check="vérifié", conflict_check_date=ANCIEN),
        {"email": "nouveau@exemple.com"},
    )
    assert ecrit["identity_verified_date"] == ANCIEN
    assert ecrit["conflict_check_date"] == ANCIEN


def test_document_incoherent_pre_correctif_s_autorepare(monkeypatch):
    """Re-soumettre non_vérifié efface une date résiduelle pour rétablir date présente ⇔ statut décidé."""
    ecrit = _maj(
        monkeypatch,
        _partie(identity_verified="non_vérifié", identity_verified_date=ANCIEN),
        {"identity_verified": "non_vérifié"},
    )
    assert ecrit["identity_verified_date"] is None

# ── update_kyc_status préserve les notes de conformité ──────────────────

import pytest  # noqa: E402

from tests._fake_firestore import install  # noqa: E402


@pytest.fixture
def magasin(monkeypatch):
    fake = install(monkeypatch, pm)
    fake.seed("parties/p1", _partie(
        identity_verified="non_vérifié",
        identity_verified_notes="Pièce vue le 3 mars — permis de conduire.",
        conflict_check="non_vérifié",
        conflict_check_notes="Recherche au registre : aucun homonyme.",
        etag="e0",
    ))
    return fake

def test_un_statut_sans_notes_garde_les_notes(magasin):
    doc, erreurs = pm.update_kyc_status(
        "p1", "identity_verified", "vérifié", source="juriste")
    assert erreurs == []
    stocke = magasin.peek("parties/p1")
    assert stocke["identity_verified"] == "vérifié"
    assert stocke["identity_verified_notes"] == (
        "Pièce vue le 3 mars — permis de conduire."
    )
    assert stocke["conflict_check_notes"] == (
        "Recherche au registre : aucun homonyme."
    )
    assert doc["identity_verified_notes"] == stocke["identity_verified_notes"]


def test_des_notes_fournies_remplacent(magasin):
    pm.update_kyc_status(
        "p1", "conflict_check", "vérifié", notes="Aucun conflit (3 dossiers).",
        source="juriste",
    )
    assert magasin.peek("parties/p1")["conflict_check_notes"] == (
        "Aucun conflit (3 dossiers)."
    )

def test_une_chaine_vide_efface_explicitement(magasin):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", notes="",
                         source="juriste")
    assert magasin.peek("parties/p1")["identity_verified_notes"] == ""

def test_les_notes_fournies_sont_assainies(magasin):
    pm.update_kyc_status(
        "p1", "identity_verified", "vérifié", notes="<b>vu</b> " + "x" * 3000,
        source="juriste",
    )
    notes = magasin.peek("parties/p1")["identity_verified_notes"]
    assert "<b>" not in notes and len(notes) <= 2000

# ── Provenance d'une vérification de conformité ──────────────────────────

import inspect  # noqa: E402

from models import concurrency, provenance  # noqa: E402
from utils import kyc  # noqa: E402


def _stored(fake):
    return fake.peek("parties/p1")


def test_a_status_transition_without_a_source_is_refused(magasin):
    """Fail closed: status transitions require an explicit kyc_source without defaulting."""
    before = _stored(magasin)
    doc, erreurs = pm.update_partie("p1", {"identity_verified": "vérifié"})
    assert doc is None and erreurs == [kyc.PROVENANCE_REQUIRED]
    assert _stored(magasin) == before

def test_an_unchanged_status_needs_no_source(magasin):
    _doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "non_vérifié", "email": "a@b.ca"})
    assert erreurs == []

def test_a_claude_inscription_is_presumed(magasin):
    _doc, erreurs = pm.update_kyc_status(
        "p1", "identity_verified", "vérifié", source="mcp")
    assert erreurs == []
    stored = _stored(magasin)
    assert stored["identity_verified_source"] == "mcp"
    assert stored["identity_verified_confirmed_at"] is None
    assert stored["identity_verified_date"] is not None
    assert kyc.is_presumed(stored, "identity_verified")
    assert not kyc.is_decided(stored, "identity_verified")


def test_a_web_resave_never_confirms_a_presumed_inscription(magasin):
    """Re-posting an unchanged presumed status on web save never confirms Claude's inscription."""
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")
    inscribed = _stored(magasin)["identity_verified_date"]

    _doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "vérifié", "email": "a@b.ca"},
        kyc_source="juriste")

    assert erreurs == []
    stored = _stored(magasin)
    assert kyc.is_presumed(stored, "identity_verified")
    assert stored["identity_verified_date"] == inscribed


def test_a_web_status_change_is_the_lawyer_s_decision(magasin):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")

    _doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "identifié"}, kyc_source="juriste")

    assert erreurs == []
    stored = _stored(magasin)
    assert stored["identity_verified_source"] == "juriste"
    assert kyc.is_decided(stored, "identity_verified")


def test_non_verifie_clears_date_source_and_confirmation(magasin):
    pm.update_kyc_status("p1", "conflict_check", "vérifié", source="mcp")
    etag = _stored(magasin)["etag"]
    pm.confirm_kyc_status("p1", "conflict_check", par="juriste",
                          expected_etag=etag)

    _doc, erreurs = pm.update_partie(
        "p1", {"conflict_check": "non_vérifié"}, kyc_source="juriste")

    assert erreurs == []
    stored = _stored(magasin)
    assert stored["conflict_check_date"] is None
    assert stored["conflict_check_source"] == ""
    assert stored["conflict_check_confirmed_at"] is None
    assert stored["conflict_check_confirmed_by"] == ""


def test_claude_can_never_change_the_lawyer_s_attestation(magasin):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="juriste")
    before = _stored(magasin)

    for status, notes in (("identifié", None), ("non_vérifié", None),
                          ("vérifié", "Ajout de Claude.")):
        doc, erreurs = pm.update_kyc_status(
            "p1", "identity_verified", status, notes=notes, source="mcp")
        assert doc is None and erreurs == [kyc.LAWYER_ATTESTATION], status
    doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "identifié"}, kyc_source="mcp")
    assert doc is None and erreurs == [kyc.LAWYER_ATTESTATION]
    assert _stored(magasin) == before


def test_a_confirmed_inscription_is_the_lawyer_s_too(magasin):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")
    pm.confirm_kyc_status("p1", "identity_verified", par="juriste",
                          expected_etag=_stored(magasin)["etag"])
    doc, erreurs = pm.update_kyc_status(
        "p1", "identity_verified", "identifié", source="mcp")
    assert doc is None and erreurs == [kyc.LAWYER_ATTESTATION]


def test_claude_may_correct_its_own_presumed_inscription(magasin):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")
    _doc, erreurs = pm.update_kyc_status(
        "p1", "identity_verified", "identifié", source="mcp")
    assert erreurs == []
    assert kyc.is_presumed(_stored(magasin), "identity_verified")


def test_a_payload_can_never_forge_the_provenance(magasin):
    """_normalize strips caller-supplied provenance keys across web, CardDAV, and MCP."""
    _doc, erreurs = pm.update_partie("p1", {
        "identity_verified": "vérifié",
        "identity_verified_source": "juriste",
        "identity_verified_confirmed_at": ANCIEN,
        "identity_verified_confirmed_by": "juriste",
        "identity_verified_date": ANCIEN,
    }, kyc_source="mcp")
    assert erreurs == []
    stored = _stored(magasin)
    assert stored["identity_verified_source"] == "mcp"
    assert stored["identity_verified_confirmed_at"] is None
    assert stored["identity_verified_date"] != ANCIEN
    assert kyc.is_presumed(stored, "identity_verified")


def test_update_kyc_status_has_no_default_source():
    param = inspect.signature(pm.update_kyc_status).parameters["source"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty
    with pytest.raises(ValueError):
        pm.update_kyc_status("p1", "identity_verified", "vérifié",
                             source="claude")


def test_create_with_a_decided_status_stamps_the_date_and_the_source(
    monkeypatch,
):
    fake = install(monkeypatch, pm)
    doc, erreurs = pm.create_partie({
        "type": "individual", "contact_role": "client", "last_name": "Roy",
        "identity_verified": "vérifié", "conflict_check": "non_vérifié",
    }, kyc_source="juriste")
    assert erreurs == []
    stored = fake.peek(f"parties/{doc['id']}")
    assert stored["identity_verified_date"] is not None
    assert stored["identity_verified_source"] == "juriste"
    assert stored["conflict_check_date"] is None

    doc, erreurs = pm.create_partie({
        "type": "individual", "contact_role": "client", "last_name": "Roy",
        "identity_verified": "vérifié",
    })
    assert doc is None and erreurs == [kyc.PROVENANCE_REQUIRED]


def test_a_carddav_put_keeps_a_presumed_inscription(magasin):
    """CardDAV PUT omits KYC keys, preserving presumed provenance across phone edits."""
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")
    data = pm.vcard_to_partie(pm.partie_to_vcard(_stored(magasin)))
    assert not set(data) & ({"identity_verified", "conflict_check"}
                            | set(kyc.PROVENANCE_KEYS))

    _doc, erreurs = pm.update_partie("p1", data)

    assert erreurs == []
    assert kyc.is_presumed(_stored(magasin), "identity_verified")


# ── confirm_kyc_status ────────────────────────────────────────────────


_CONFIRM_KEYS = {"identity_verified_confirmed_at",
                 "identity_verified_confirmed_by",
                 "updated_at", "etag", "updated_via"}


def _presumed(fake):
    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="mcp")
    fake.reset_logs()
    return _stored(fake)["etag"]


def test_confirm_writes_only_its_keys_in_a_transaction(magasin):
    etag = _presumed(magasin)
    before = _stored(magasin)

    doc, erreurs = pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag=etag)

    assert erreurs == []
    after = _stored(magasin)
    moved = {k for k in set(before) | set(after)
             if before.get(k) != after.get(k)}
    assert moved <= _CONFIRM_KEYS
    assert {"identity_verified_confirmed_at", "identity_verified_confirmed_by",
            "etag", "updated_at"} <= moved
    assert [c.ops for c in magasin.commits] == [(("update", "parties/p1"),)]
    assert all(c.transaction is not None for c in magasin.commits)
    assert after["identity_verified_confirmed_by"] == "juriste"
    assert kyc.is_decided(after, "identity_verified")
    assert doc["etag"] == after["etag"]


def test_confirm_refuses_what_is_not_presumed(magasin):
    etag = _stored(magasin)["etag"]
    doc, erreurs = pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag=etag)
    assert doc is None and erreurs == [pm.KYC_NOTHING_TO_CONFIRM]

    pm.update_kyc_status("p1", "identity_verified", "vérifié", source="juriste")
    etag = _stored(magasin)["etag"]
    doc, erreurs = pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag=etag)
    assert erreurs == [pm.KYC_NOTHING_TO_CONFIRM]


def test_confirm_refuses_a_stale_or_missing_version(magasin):
    _presumed(magasin)
    before = _stored(magasin)
    assert pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag="perimee",
    )[1] == [concurrency.STALE_ETAG_ERROR]
    assert pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste",
    )[1] == [pm.KYC_CONFIRM_NEEDS_VERSION]
    assert _stored(magasin) == before and magasin.commits == []


def test_an_inscription_landing_after_the_page_is_never_confirmed_unseen(
    magasin,
):
    etag = _presumed(magasin)
    pm.update_kyc_status("p1", "identity_verified", "identifié", source="mcp")

    doc, erreurs = pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag=etag)

    assert doc is None and erreurs == [concurrency.STALE_ETAG_ERROR]
    assert kyc.is_presumed(_stored(magasin), "identity_verified")


def test_the_connector_can_never_confirm(magasin):
    etag = _presumed(magasin)
    with provenance.writing_via("mcp", tool="record_kyc_status"):
        doc, erreurs = pm.confirm_kyc_status(
            "p1", "identity_verified", par="juriste", expected_etag=etag)
    assert doc is None and erreurs == [pm.KYC_CONFIRM_APP_ONLY]
    assert kyc.is_presumed(_stored(magasin), "identity_verified")


def test_confirm_works_on_a_contact_with_an_invalid_legacy_field(magasin):
    """Confirmation uses a partial update so invalid legacy fields never block compliance confirmation."""
    _presumed(magasin)
    magasin.external_write("parties/p1", {**_stored(magasin),
                                          "phone_cell": "pas un numéro"})
    etag = _stored(magasin)["etag"]

    _doc, erreurs = pm.confirm_kyc_status(
        "p1", "identity_verified", par="juriste", expected_etag=etag)

    assert erreurs == []
    assert _stored(magasin)["phone_cell"] == "pas un numéro"

# ── Claude ne passe jamais par-dessus une décision du juriste ─────────────


def test_a_lawyer_decision_landing_before_claude_s_commit_is_never_reverted(
    magasin,
):
    """Claude writes via CAS against its read so a concurrent lawyer decision is never overwritten."""
    rival = {**_stored(magasin), "identity_verified": "identifié",
             "identity_verified_source": "juriste",
             "identity_verified_date": ANCIEN, "etag": "e-juriste"}

    def _hook(info) -> None:
        if any(path == "parties/p1" for _op, path in info.ops):
            remove()
            magasin.external_write("parties/p1", rival)

    remove = magasin.add_commit_hook(_hook)

    doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "vérifié"}, kyc_source="mcp")

    assert doc is None and erreurs == [concurrency.STALE_ETAG_ERROR]
    stored = _stored(magasin)
    assert stored["identity_verified"] == "identifié"
    assert stored["etag"] == "e-juriste"
    assert kyc.is_decided(stored, "identity_verified")


def test_claude_s_notes_never_land_on_a_confirmation_made_in_between(
    magasin, monkeypatch,
):
    """Notes-only Claude writes verify version against concurrent lawyer confirmations."""
    _presumed(magasin)
    notes_before = _stored(magasin)["identity_verified_notes"]
    real_get = pm.get_partie
    calls = {"n": 0}

    def racing_get(pid):
        doc = real_get(pid)
        calls["n"] += 1
        if calls["n"] == 1:
            magasin.external_write("parties/p1", {
                **_stored(magasin),
                "identity_verified_confirmed_at": ANCIEN,
                "identity_verified_confirmed_by": "juriste",
                "etag": "e-confirme"})
        return doc

    monkeypatch.setattr(pm, "get_partie", racing_get)

    doc, erreurs = pm.update_kyc_status(
        "p1", "identity_verified", "vérifié", notes="Ajout de Claude.",
        source="mcp")

    assert doc is None and erreurs == [concurrency.STALE_ETAG_ERROR]
    stored = _stored(magasin)
    assert stored["identity_verified_notes"] == notes_before
    assert kyc.is_decided(stored, "identity_verified")

# ── Vocabulaire KYC (« Identifié », « Vérifié », « À faire ») ─────────────

CONFIRME = datetime(2026, 6, 21, 9, 30, tzinfo=timezone.utc)


def _provenance(doc: dict, field: str = kyc.FIELD_IDENTITY) -> dict:
    """Return the four provenance keys of *field*."""
    return {key: doc.get(key) for key in (
        kyc.date_key(field), kyc.source_key(field),
        kyc.confirmed_at_key(field), kyc.confirmed_by_key(field))}

def test_the_statuses_read_in_d1_order():
    """Tuple order defines display order; « À faire » retains key non_vérifié."""
    assert kyc.IDENTITY_STATUSES == ("identifié", "vérifié", "non_vérifié")
    assert kyc.CONFLICT_STATUSES == ("non_vérifié", "vérifié", "conflit_détecté")
    assert kyc.STATUSES == {kyc.FIELD_IDENTITY: kyc.IDENTITY_STATUSES,
                            kyc.FIELD_CONFLICT: kyc.CONFLICT_STATUSES}
    assert kyc.NON_VERIFIE == "non_vérifié"


def test_identifie_and_verifie_decide_the_identity_check():
    assert kyc.DECIDED == {
        kyc.FIELD_IDENTITY: ("identifié", "vérifié"),
        kyc.FIELD_CONFLICT: ("vérifié", "conflit_détecté"),
    }
    for field in kyc.FIELDS:
        assert set(kyc.DECIDED[field]) < set(kyc.STATUSES[field]), field
        assert kyc.NON_VERIFIE not in kyc.DECIDED[field], field

def test_the_labels_are_the_fiche_s_four_words():
    assert kyc.STATUS_LABELS == {
        "identifié": "Identifié",
        "vérifié": "Vérifié",
        "non_vérifié": "À faire",
        "conflit_détecté": "Conflit détecté",
    }
    assert set(kyc.STATUS_LABELS) == (
        set(kyc.IDENTITY_STATUSES) | set(kyc.CONFLICT_STATUSES))

def test_a_retired_status_names_a_current_successor():
    assert kyc.RETIRED_STATUSES == {
        kyc.FIELD_IDENTITY: {"exempté": "identifié"},
        kyc.FIELD_CONFLICT: {},
    }
    for field, retired in kyc.RETIRED_STATUSES.items():
        for old, successor in retired.items():
            assert successor in kyc.STATUSES[field], (field, old)
            assert old not in kyc.STATUSES[field], (field, old)
            assert old not in kyc.STATUS_LABELS, (field, old)
    assert (kyc.RETIRED_STATUSES[kyc.FIELD_IDENTITY]["exempté"]
            in kyc.DECIDED[kyc.FIELD_IDENTITY])

def test_canonical_status_rewrites_only_a_retired_key():
    assert kyc.canonical_status(kyc.FIELD_IDENTITY, "exempté") == "identifié"
    for value in kyc.IDENTITY_STATUSES + ("à_vérifier", ""):
        assert kyc.canonical_status(kyc.FIELD_IDENTITY, value) == value
    for value in kyc.CONFLICT_STATUSES + ("exempté", "à_vérifier", ""):
        assert kyc.canonical_status(kyc.FIELD_CONFLICT, value) == value
    with pytest.raises(ValueError):
        kyc.canonical_status("statut", "exempté")

@pytest.mark.parametrize("valeur", [["exempté"], {"statut": "exempté"}, None],
                         ids=["liste", "dictionnaire", "none"])
def test_canonical_status_returns_a_non_string_unchanged(valeur):
    """canonical_status passes non-string stored values through without raising."""
    for field in kyc.FIELDS:
        assert kyc.canonical_status(field, valeur) is valeur


def test_choices_pair_each_status_with_its_label_in_order():
    assert kyc.choices(kyc.FIELD_IDENTITY) == (
        ("identifié", "Identifié"), ("vérifié", "Vérifié"),
        ("non_vérifié", "À faire"))
    assert kyc.choices(kyc.FIELD_CONFLICT) == (
        ("non_vérifié", "À faire"), ("vérifié", "Vérifié"),
        ("conflit_détecté", "Conflit détecté"))
    for field in kyc.FIELDS:
        assert kyc.choices(field) == tuple(
            (key, kyc.STATUS_LABELS[key]) for key in kyc.STATUSES[field])


def test_stored_status_reads_exempte_as_identifie():
    legacy = {kyc.FIELD_IDENTITY: "exempté"}
    assert kyc.stored_status(legacy, kyc.FIELD_IDENTITY) == "identifié"
    assert kyc.is_decided(legacy, kyc.FIELD_IDENTITY)
    presumed = {**legacy, kyc.source_key(kyc.FIELD_IDENTITY): kyc.SOURCE_MCP}
    assert kyc.is_presumed(presumed, kyc.FIELD_IDENTITY)
    assert not kyc.is_decided(presumed, kyc.FIELD_IDENTITY)
    assert kyc.stored_status({}, kyc.FIELD_IDENTITY) == kyc.NON_VERIFIE
    assert kyc.stored_status(None, kyc.FIELD_IDENTITY) == kyc.NON_VERIFIE
    assert kyc.stored_status(
        {kyc.FIELD_CONFLICT: "exempté"}, kyc.FIELD_CONFLICT) == "exempté"

def test_the_check_names_map_onto_the_two_fields():
    assert kyc.CHECK_FIELDS == {"identity": kyc.FIELD_IDENTITY,
                                "conflict": kyc.FIELD_CONFLICT}
    assert set(kyc.CHECK_FIELDS.values()) == set(kyc.FIELDS)
    assert len(set(kyc.CHECK_FIELDS.values())) == len(kyc.CHECK_FIELDS)


# ── Legacy « exempté » ─────────────────────────────────────────────────

_EXEMPTE = {
    "ancien": dict(identity_verified_source=""),
    "juriste": dict(identity_verified_source="juriste"),
    "presume": dict(identity_verified_source="mcp"),
    "confirme": dict(identity_verified_source="mcp",
                     identity_verified_confirmed_at=CONFIRME,
                     identity_verified_confirmed_by="juriste"),
}


@pytest.fixture(params=list(_EXEMPTE))
def exempte(request, monkeypatch):
    """A contact storing legacy « exempté »."""
    fake = install(monkeypatch, pm)
    fake.seed("parties/p1", _partie(
        identity_verified="exempté", identity_verified_date=ANCIEN,
        etag="e0", **_EXEMPTE[request.param]))
    return fake


def test_every_reader_gives_identifie_with_its_provenance(exempte):
    stored = exempte.peek("parties/p1")

    for read in (pm.get_partie("p1"), pm.get_partie_strict("p1"),
                 pm.get_parties_bulk(["p1"])["p1"]):
        assert read[kyc.FIELD_IDENTITY] == "identifié"
        assert _provenance(read) == _provenance(stored)
        for judge in (kyc.is_presumed, kyc.is_decided):
            assert (judge(read, kyc.FIELD_IDENTITY)
                    == judge(stored, kyc.FIELD_IDENTITY)), judge.__name__
        assert read[kyc.FIELD_CONFLICT] == stored[kyc.FIELD_CONFLICT]

    assert exempte.peek("parties/p1") == stored
    assert exempte.commits == []

def test_an_unrelated_save_stores_identifie_with_its_provenance(exempte):
    """Full-doc save purges stored « exempté » into « identifié » while keeping provenance."""
    before = exempte.peek("parties/p1")

    _doc, erreurs = pm.update_partie("p1", {"email": "a@b.ca"})

    assert erreurs == []
    after = exempte.peek("parties/p1")
    assert after["email"] == "a@b.ca"
    assert after[kyc.FIELD_IDENTITY] == "identifié"
    assert _provenance(after) == _provenance(before)


@pytest.mark.parametrize("stocke", ["exempté", "identifié"])
def test_a_stale_page_posting_exempte_stamps_nothing(monkeypatch, stocke):
    """Stale form re-posting « exempté » is not a transition and stores « identifié »."""
    fake = install(monkeypatch, pm)
    fake.seed("parties/p1", _partie(
        identity_verified=stocke, identity_verified_date=ANCIEN,
        identity_verified_source="juriste", etag="e0"))
    before = fake.peek("parties/p1")

    _doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "exempté", "email": "a@b.ca"},
        expected_etag="e0", kyc_source="juriste")

    assert erreurs == []
    after = fake.peek("parties/p1")
    assert after[kyc.FIELD_IDENTITY] == "identifié"
    assert after["identity_verified_date"] == ANCIEN
    assert _provenance(after) == _provenance(before)

def test_exempte_posted_from_a_faire_is_the_lawyer_s_identifie(magasin):
    _doc, erreurs = pm.update_partie(
        "p1", {"identity_verified": "exempté"}, kyc_source="juriste")

    assert erreurs == []
    stored = _stored(magasin)
    assert stored[kyc.FIELD_IDENTITY] == "identifié"
    assert stored["identity_verified_source"] == "juriste"
    assert stored["identity_verified_date"] is not None
    assert kyc.is_decided(stored, kyc.FIELD_IDENTITY)


@pytest.mark.parametrize("source", kyc.VALID_SOURCES)
def test_update_kyc_status_refuses_the_retired_status(magasin, source):
    before = _stored(magasin)

    doc, erreurs = pm.update_kyc_status(
        "p1", kyc.FIELD_IDENTITY, "exempté", source=source)

    assert doc is None and erreurs == ["Statut invalide."]
    assert _stored(magasin) == before and magasin.commits == []


@pytest.mark.parametrize("stocke, source", [
    ("identifié", "juriste"), ("identifié", ""), ("exempté", ""),
    ("exempté", "juriste"),
])
def test_claude_never_writes_over_the_lawyer_s_identifie(
    monkeypatch, stocke, source,
):
    """« Identifié » (and legacy « exempté ») is a lawyer attestation protected against Claude overwrites."""
    fake = install(monkeypatch, pm)
    fake.seed("parties/p1", _partie(
        identity_verified=stocke, identity_verified_date=ANCIEN,
        identity_verified_source=source, etag="e0"))
    before = fake.peek("parties/p1")

    for status in kyc.IDENTITY_STATUSES:
        notes = "Ajout de Claude." if status == "identifié" else None
        doc, erreurs = pm.update_kyc_status(
            "p1", kyc.FIELD_IDENTITY, status, notes=notes, source="mcp")
        assert doc is None and erreurs == [kyc.LAWYER_ATTESTATION], status
    doc, erreurs = pm.update_partie(
        "p1", {kyc.FIELD_IDENTITY: "vérifié"}, kyc_source="mcp")
    assert doc is None and erreurs == [kyc.LAWYER_ATTESTATION]

    assert fake.peek("parties/p1") == before and fake.commits == []


def test_claude_s_identifie_is_presumed_until_the_lawyer_confirms(magasin):
    _doc, erreurs = pm.update_kyc_status(
        "p1", kyc.FIELD_IDENTITY, "identifié", source="mcp")

    assert erreurs == []
    inscribed = _stored(magasin)
    assert inscribed[kyc.FIELD_IDENTITY] == "identifié"
    assert inscribed["identity_verified_source"] == "mcp"
    assert inscribed["identity_verified_date"] is not None
    assert kyc.is_presumed(inscribed, kyc.FIELD_IDENTITY)
    assert not kyc.is_decided(inscribed, kyc.FIELD_IDENTITY)

    _doc, erreurs = pm.confirm_kyc_status(
        "p1", kyc.FIELD_IDENTITY, par="juriste",
        expected_etag=inscribed["etag"])

    assert erreurs == []
    confirmed = _stored(magasin)
    assert kyc.is_decided(confirmed, kyc.FIELD_IDENTITY)
    assert not kyc.is_presumed(confirmed, kyc.FIELD_IDENTITY)
    assert confirmed["identity_verified_confirmed_by"] == "juriste"
    assert (confirmed["identity_verified_date"]
            == inscribed["identity_verified_date"])

@pytest.mark.parametrize("valeur", [["vérifié"], {"statut": "exempté"}],
                         ids=["liste", "dictionnaire"])
def test_a_non_string_stored_status_never_raises(monkeypatch, valeur):
    """Non-string stored statuses pass through RETIRED_STATUSES checks without raising."""
    for field in kyc.FIELDS:
        with pytest.raises(TypeError):
            kyc.RETIRED_STATUSES[field].get(valeur)
    fake = install(monkeypatch, pm)
    fake.seed("parties/p1", _partie(
        identity_verified=valeur, conflict_check=valeur, etag="e0"))

    for read in (pm.get_partie_strict("p1"), pm.get_partie("p1"),
                 pm.get_parties_bulk(["p1"])["p1"]):
        for field in kyc.FIELDS:
            assert read[field] == valeur
            status = kyc.stored_status(read, field)
            assert isinstance(status, str)
            assert status not in kyc.DECIDED[field]
            assert not kyc.is_decided(read, field)
            assert not kyc.is_presumed(read, field)
    assert pm._migrate_kyc(None) is None

    _doc, erreurs = pm.update_partie("p1", {"email": "a@b.ca"})

    assert erreurs == []
    stored = fake.peek("parties/p1")
    assert stored["email"] == "a@b.ca"
    assert all(stored[field] == valeur for field in kyc.FIELDS)
