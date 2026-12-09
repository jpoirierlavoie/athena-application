"""Declared entry-type tables (ENTRY_TYPES and PURPOSE_TYPES): derived vocabularies, families, suggestions, and labels."""

import os
import pathlib
import sys
from unittest import mock

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import mcp.handlers as handlers
    from models import admin_ledger as al
    from models import trust
    from services import comptabilite as svc

ADMIN_KINDS_TODAY = (
    "encaissement_facture", "recette_autre", "dépense", "remboursement_depense",
    "prélèvement", "apport", "virement_interne_sortant",
    "virement_interne_entrant", "avance_honoraires", "remise_tps_tvq",
    "remboursement_tps_tvq", "paiement_carte", "correction",
)
ADMIN_LABELS_TODAY = {
    "encaissement_facture": "Encaissement de facture",
    "recette_autre": "Autre recette",
    "dépense": "Dépense",
    "prélèvement": "Prélèvement de l'avocat",
    "apport": "Apport de l'avocat",
    "remboursement_depense": "Remboursement de dépense",
    "virement_interne_sortant": "Virement interne (sortant)",
    "virement_interne_entrant": "Virement interne (entrant)",
    "avance_honoraires": "Avance d'honoraires",
    "remise_tps_tvq": "Remise de TPS/TVQ",
    "remboursement_tps_tvq": "Remboursement de TPS/TVQ",
    "paiement_carte": "Paiement de carte",
    "correction": "Correction",
}
TRUST_LABELS_TODAY = [
    ("avance_honoraires", "Avance d'honoraires"),
    ("dépôt_client", "Dépôt du client"),
    ("règlement", "Règlement"),
    ("virement_honoraires", "Paiement d'honoraires"),
    ("remise_client", "Remise au client"),
    ("déboursé_tiers", "Déboursé à un tiers"),
    ("virement_inter_dossiers", "Virement inter-dossiers"),
    ("intérêts", "Intérêts"),
    ("frais_bancaires", "Frais bancaires"),
    ("correction", "Correction"),
    ("autre", "Autre"),
]
ENTRY_FORM_PURPOSES_BY_FAMILY = (
    "avance_honoraires", "dépôt_client",
    "virement_honoraires", "remise_client", "déboursé_tiers",
    "règlement", "autre",
    "intérêts", "frais_bancaires",
)


def test_the_administration_kinds_and_labels_are_today_s():
    assert al.VALID_KINDS == ADMIN_KINDS_TODAY
    assert al.KIND_LABELS == ADMIN_LABELS_TODAY
    assert svc.ADMIN_KIND_LABELS == ADMIN_LABELS_TODAY


def test_the_trust_purposes_and_labels_are_today_s_order_included():
    assert trust.VALID_PURPOSES == tuple(p for p, _label in TRUST_LABELS_TODAY)
    assert list(trust.PURPOSE_LABELS.items()) == TRUST_LABELS_TODAY
    assert list(svc.TRUST_PURPOSE_LABELS.items()) == TRUST_LABELS_TODAY


def test_the_trust_entry_form_offers_its_purposes_family_by_family():
    from routes import trust as trust_routes
    assert trust_routes.ENTRY_FORM_PURPOSES == ENTRY_FORM_PURPOSES_BY_FAMILY


def test_the_administration_table_is_the_vocabulary():
    assert tuple(al.ENTRY_TYPES) == al.VALID_KINDS
    assert tuple(al.KIND_LABELS) == al.VALID_KINDS
    assert all(isinstance(t, al.EntryType) for t in al.ENTRY_TYPES.values())


def test_the_trust_table_is_the_vocabulary():
    assert tuple(trust.PURPOSE_TYPES) == trust.VALID_PURPOSES
    assert tuple(trust.PURPOSE_LABELS) == trust.VALID_PURPOSES
    assert all(isinstance(t, trust.PurposeType)
               for t in trust.PURPOSE_TYPES.values())


def _members(table: dict, family: str) -> set:
    return {code for code, t in table.items() if t.family == family}

ADMIN_FAMILY_RULES = {
    "dépenses": al.CATEGORY_KINDS,
    "recettes": al.REVENUE_KINDS,
    "argent_clients": al.ADVANCE_KINDS,
    "argent_avocat": al.OWNER_KINDS,
    "virements": al.INTERNAL_TRANSFER_KINDS,
    "tps_tvq": al.SALES_TAX_KINDS,
    "particulières": tuple(k for k in ADMIN_KINDS_TODAY
                           if k not in al._SIMPLE_KINDS),
}


def test_each_administration_family_is_its_rule_set():
    assert tuple(al.KIND_FAMILIES) == tuple(ADMIN_FAMILY_RULES)
    for family, rule in ADMIN_FAMILY_RULES.items():
        assert _members(al.ENTRY_TYPES, family) == set(rule), family
    assert ADMIN_FAMILY_RULES["particulières"] == ("paiement_carte", "correction")

TRUST_FAMILY_RULES = {
    "reçues": tuple(p for p, d in trust.PURPOSE_DIRECTIONS.items()
                    if d == "recette"),
    "versées": tuple(p for p, d in trust.PURPOSE_DIRECTIONS.items()
                     if d == "déboursé") + (trust.FEE_PAYMENT_PURPOSE,),
    "selon_le_cas": ("règlement", "autre"),
    "compte_bancaire": tuple(p for p in trust.NO_DOSSIER_PURPOSES
                             if p != trust.REVERSAL_PURPOSE),
    "particulières": (trust.TRANSFER_PURPOSE, trust.REVERSAL_PURPOSE),
}


def test_each_trust_family_is_its_rule_set():
    assert tuple(trust.PURPOSE_FAMILIES) == tuple(TRUST_FAMILY_RULES)
    for family, rule in TRUST_FAMILY_RULES.items():
        assert _members(trust.PURPOSE_TYPES, family) == set(rule), family
    assert not set(TRUST_FAMILY_RULES["selon_le_cas"]) & set(trust.PURPOSE_DIRECTIONS)
    assert set(ENTRY_FORM_PURPOSES_BY_FAMILY) == (
        set(trust.VALID_PURPOSES) - _members(trust.PURPOSE_TYPES, "particulières"))


def test_every_family_has_its_own_french_label_and_a_member():
    for families, table in ((al.KIND_FAMILIES, al.ENTRY_TYPES),
                            (trust.PURPOSE_FAMILIES, trust.PURPOSE_TYPES)):
        for family, label in families.items():
            assert label and label[0].isupper(), family
            assert _members(table, family), family
        assert {t.family for t in table.values()} <= set(families)
        assert len(set(families.values())) == len(families)
    assert list(al.KIND_FAMILIES.values()) == [
        "Dépenses", "Recettes du cabinet", "Argent des clients",
        "Argent de l'avocat", "Virements", "TPS/TVQ", "Écritures particulières"]
    assert list(trust.PURPOSE_FAMILIES.values()) == [
        "Sommes reçues", "Sommes versées", "Selon le cas", "Compte bancaire",
        "Écritures particulières"]


def test_sources_and_prefills_are_closed_vocabularies():
    from utils import contreparties as cp
    for table in (al.ENTRY_TYPES, trust.PURPOSE_TYPES):
        for code, t in table.items():
            assert isinstance(t.sources, tuple), code
            assert set(t.sources) <= set(cp.SOURCES), code
            assert len(set(t.sources)) == len(t.sources), code
            assert t.prefill in cp.PREFILLS + ("",), code


def _profile(table: dict, code: str) -> tuple:
    return table[code].sources, table[code].prefill


def test_payments_to_third_parties_suggest_suppliers_and_professionals():
    from utils import contreparties as cp
    third_parties = ((cp.SOURCE_SUPPLIERS, cp.SOURCE_PROFESSIONALS), "")
    for kind in al.CATEGORY_KINDS:
        assert _profile(al.ENTRY_TYPES, kind) == third_parties, kind
    assert _profile(trust.PURPOSE_TYPES, "déboursé_tiers") == third_parties


def test_client_receipts_suggest_the_clients_the_dossier_s_first():
    from utils import contreparties as cp
    assert _profile(al.ENTRY_TYPES, "encaissement_facture") == (
        (cp.SOURCE_INVOICE_CLIENT, cp.SOURCE_DOSSIER_CLIENTS, cp.SOURCE_CLIENTS),
        cp.PREFILL_INVOICE_CLIENT)
    for kind in al.ADVANCE_KINDS:
        assert _profile(al.ENTRY_TYPES, kind) == (
            (cp.SOURCE_DOSSIER_CLIENTS, cp.SOURCE_CLIENTS), ""), kind
    for purpose in ("avance_honoraires", "dépôt_client", "remise_client"):
        assert _profile(trust.PURPOSE_TYPES, purpose) == (
            (cp.SOURCE_DOSSIER_CLIENTS, cp.SOURCE_CLIENTS),
            cp.PREFILL_CHOSEN_CLIENT), purpose


def test_an_other_receipt_and_the_either_way_purposes():
    from utils import contreparties as cp
    assert _profile(al.ENTRY_TYPES, "recette_autre") == (
        (cp.SOURCE_DOSSIER_CLIENTS, cp.SOURCE_CLIENTS, cp.SOURCE_SUPPLIERS,
         cp.SOURCE_PROFESSIONALS), "")
    for purpose in TRUST_FAMILY_RULES["selon_le_cas"]:
        assert _profile(trust.PURPOSE_TYPES, purpose) == (
            (cp.SOURCE_DOSSIER_PARTIES,), ""), purpose


def test_the_lawyer_s_own_money_is_prefilled_with_the_lawyer_s_name():
    from utils import contreparties as cp
    for kind in al.OWNER_KINDS:
        assert _profile(al.ENTRY_TYPES, kind) == ((), cp.PREFILL_LAWYER), kind


def test_tps_tvq_goes_to_the_tax_authority_revenu_quebec_first():
    from utils import contreparties as cp
    for kind in al.SALES_TAX_KINDS:
        assert _profile(al.ENTRY_TYPES, kind) == (
            (cp.SOURCE_TAX_AUTHORITIES,), cp.PREFILL_TAX_AUTHORITY), kind
    assert cp.TAX_AUTHORITIES == ("Revenu Québec", "Agence du revenu du Canada")


def test_a_virement_suggests_the_trust_account_and_the_bank_entries_take_the_bank():
    from utils import contreparties as cp
    for kind in al.INTERNAL_TRANSFER_KINDS:
        assert _profile(al.ENTRY_TYPES, kind) == ((cp.SOURCE_TRUST_ACCOUNT,), ""), kind
    for purpose in TRUST_FAMILY_RULES["compte_bancaire"]:
        assert _profile(trust.PURPOSE_TYPES, purpose) == ((), cp.PREFILL_BANK), purpose


def test_the_structural_entries_and_the_fee_payment_take_nothing():
    for kind in ADMIN_FAMILY_RULES["particulières"]:
        assert _profile(al.ENTRY_TYPES, kind) == ((), ""), kind
    for purpose in TRUST_FAMILY_RULES["particulières"] + (trust.FEE_PAYMENT_PURPOSE,):
        assert _profile(trust.PURPOSE_TYPES, purpose) == ((), ""), purpose


def test_every_form_kind_names_its_counterparty_field():
    for kind, t in al.ENTRY_TYPES.items():
        on_the_form = kind in al._SIMPLE_KINDS
        assert bool(t.placeholder) == on_the_form, kind
        assert t.placeholder.startswith("Ex. : ") or not on_the_form, kind
        assert bool(t.payee_label) == (kind != al.REVERSAL_KIND), kind

PAYEE_LABELS_PLANNED = {
    "encaissement_facture": "Reçu de",
    "recette_autre": "Reçu de",
    "dépense": "Fournisseur",
    "remboursement_depense": "Fournisseur",
    "prélèvement": "Versé à",
    "apport": "Reçu de",
    "virement_interne_sortant": "Compte de contrepartie",
    "virement_interne_entrant": "Compte de contrepartie",
    "avance_honoraires": "Reçu de",
    "remise_tps_tvq": "Administration fiscale",
    "remboursement_tps_tvq": "Administration fiscale",
    "paiement_carte": "Compte de contrepartie",
    "correction": "",
}


def test_the_payee_labels_are_pinned_and_read_with_the_direction():
    assert {kind: t.payee_label for kind, t in al.ENTRY_TYPES.items()} == (
        PAYEE_LABELS_PLANNED)
    for kind, label in PAYEE_LABELS_PLANNED.items():
        if label == "Reçu de":
            assert al._KIND_DIRECTION[kind] == "recette", kind
        elif label == "Versé à":
            assert al._KIND_DIRECTION[kind] == "déboursé", kind


def test_the_examples_name_the_fixed_names():
    from utils import contreparties as cp
    for kind in al.INTERNAL_TRANSFER_KINDS:
        assert al.ENTRY_TYPES[kind].placeholder == f"Ex. : {cp.TRUST_ACCOUNT_NAME}"
    for kind in al.SALES_TAX_KINDS:
        assert al.ENTRY_TYPES[kind].placeholder == f"Ex. : {cp.TAX_AUTHORITIES[0]}"


def test_the_trust_payee_labels_are_the_register_column_s_two_halves():
    assert tuple(trust.PAYEE_LABELS) == trust.VALID_DIRECTIONS
    assert " / ".join(trust.PAYEE_LABELS.values()) == dict(
        trust.BARREAU_COLUMNS)["counterparty"]



def test_the_kinds_with_a_supplier_invoice_number_are_the_connector_s():
    accepted = {kind for kind, keys in handlers._ADMIN_KIND_ARGS.items()
                if "supplier_invoice_ref" in keys}
    assert set(al.SUPPLIER_REF_KINDS) == accepted
    assert al.SUPPLIER_REF_KINDS == al.CATEGORY_KINDS + ("recette_autre",)


def test_the_vocabulary_module_is_pure():
    """Vocabulary module remains pure stdlib so models and connector handlers can both import it."""
    import ast
    path = _ATHENA / "utils" / "contreparties.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        for module in modules:
            assert module.split(".")[0] in sys.stdlib_module_names, module


def test_the_keys_are_distinct_and_all_listed():
    """Suggestion and pre-fill lookup keys must remain globally distinct across both registers."""
    from utils import contreparties as cp
    for prefix, listed in (("SOURCE_", cp.SOURCES), ("PREFILL_", cp.PREFILLS)):
        declared = [value for name, value in vars(cp).items()
                    if name.startswith(prefix) and isinstance(value, str)]
        assert len(set(listed)) == len(listed), prefix
        assert sorted(declared) == sorted(listed), prefix
