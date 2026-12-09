"""Contrôles purs de reprise (mcp/import_audit.py) sur dictionnaires nus, sans modèle ni Firestore."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from mcp import import_audit as ia


def _ctx(**over):
    base = {
        "dossier": {"id": "d1", "status": "actif", "closed_date": None},
        "time_entries": [],
        "expenses": [],
        "invoices": [],
    }
    base.update(over)
    return base


def _codes(ctx, **kw):
    return {f["code"] for f in ia.run_checks(ctx, **kw)}


def _entry(eid, *, amount=45000, invoiced=False, invoice_id="",
           description="Rédaction", date="2019-11-04"):
    return {"id": eid, "amount": amount, "invoiced": invoiced,
            "invoice_id": invoice_id, "description": description, "date": date}


def _invoice(iid="i1", *, number="2019-F014", status="payée", subtotal=45000,
             items=None, **marks):
    return {
        "invoice": {"id": iid, "invoice_number": number, "status": status,
                    "subtotal": subtotal, "total": subtotal, **marks},
        "line_items": items if items is not None else [
            {"id": "li1", "source_id": "e1", "amount": subtotal},
        ],
    }



def test_le_registre_est_complet_et_sans_doublon():
    assert len(ia.ALL_CODES) == len(set(ia.ALL_CODES)) == 7
    assert set(ia.SEVERITY_BY_CODE) == set(ia.ALL_CODES)
    assert set(ia.LABEL_BY_CODE) == set(ia.ALL_CODES)
    for code in ia.ALL_CODES:
        assert ia.SEVERITY_BY_CODE[code] in (ia.MANQUEMENT, ia.SIGNALEMENT)
        assert ia.LABEL_BY_CODE[code]


def test_un_dossier_propre_ne_declenche_rien():
    assert _codes(_ctx()) == set()


def test_chaque_detail_renvoie_a_l_application():
    """Chaque détail pointe vers l'application pour les actions de suppression."""
    ctx = _ctx(
        dossier={"id": "d1", "status": "fermé", "closed_date": None},
        time_entries=[_entry("e1"), _entry("e2")],
        invoices=[_invoice(status="brouillon")],
    )
    findings = ia.run_checks(ctx)
    assert findings
    for f in findings:
        assert f["detail"]
        assert "application" in f["detail"].lower()


def test_les_details_nomment_la_voie_du_connecteur_quand_elle_existe():
    """Chaque détail nomme l'outil MCP équivalent lorsqu'il existe (import_invoice pour IMP-01)."""
    ctx = _ctx(
        dossier={"id": "d1", "status": "fermé", "closed_date": "x"},
        time_entries=[_entry("e1"), _entry("e2")],
    )
    imp01 = {f["code"]: f for f in ia.run_checks(ctx)}["IMP-01"]["detail"]
    assert "import_invoice" in imp01
    assert "NOUVEAU numéro" in imp01
    assert "Facturez-les" not in imp01

    drafts = _ctx(invoices=[_invoice(status="brouillon", imported=True)])
    assert "update_invoice" in {
        f["code"]: f for f in ia.run_checks(drafts)}["IMP-07"]["detail"]

    mismatch = _ctx(invoices=[_invoice(subtotal=45000, items=[
        {"id": "li1", "source_id": "e1", "amount": 40000}])])
    imp02 = {f["code"]: f for f in ia.run_checks(mismatch)}["IMP-02"]["detail"]
    assert "update_invoice" in imp02
    assert "tant qu'un paiement y est inscrit" in imp02

    twins = _ctx(time_entries=[_entry("e1"), _entry("e2")])
    imp04 = {f["code"]: f for f in ia.run_checks(twins)}["IMP-04"]["detail"]
    assert "update_invoice" in imp04
    assert "y annuler" not in imp04



def test_imp01_travail_non_facture_sur_dossier_ferme():
    ctx = _ctx(dossier={"id": "d1", "status": "fermé", "closed_date": "x"},
               time_entries=[_entry("e1")])
    assert "IMP-01" in _codes(ctx)


def test_imp01_se_tait_sur_un_dossier_actif():
    assert "IMP-01" not in _codes(_ctx(time_entries=[_entry("e1")]))


def test_imp01_se_tait_quand_tout_est_facture():
    ctx = _ctx(dossier={"id": "d1", "status": "fermé", "closed_date": "x"},
               time_entries=[_entry("e1", invoiced=True, invoice_id="i1")],
               invoices=[_invoice()])
    assert "IMP-01" not in _codes(ctx)



def test_imp02_total_incoherent():
    ctx = _ctx(invoices=[_invoice(subtotal=45000, items=[
        {"id": "li1", "source_id": "e1", "amount": 40000}])])
    assert "IMP-02" in _codes(ctx)


def test_imp02_se_tait_quand_les_postes_sont_illisibles():
    """Des postes vides sur une facture non nulle signalent une lecture échouée, pas IMP-02."""
    ctx = _ctx(invoices=[_invoice(subtotal=45000, items=[])])
    assert "IMP-02" not in _codes(ctx)


def test_imp02_tolere_un_poste_d_ajustement():
    ctx = _ctx(invoices=[_invoice(subtotal=40000, items=[
        {"id": "li1", "source_id": "e1", "amount": 45000},
        {"id": "li2", "source_id": "", "amount": -5000},
    ])])
    assert "IMP-02" not in _codes(ctx)



def test_imp03_poste_orphelin():
    ctx = _ctx(time_entries=[_entry("e1")],
               invoices=[_invoice(items=[
                   {"id": "li1", "source_id": "disparue", "amount": 45000}])])
    assert "IMP-03" in _codes(ctx)


def test_imp03_ignore_le_poste_d_ajustement_qui_n_a_jamais_de_source():
    ctx = _ctx(time_entries=[_entry("e1")],
               invoices=[_invoice(items=[
                   {"id": "li1", "source_id": "e1", "amount": 45000},
                   {"id": "li2", "source_id": "", "amount": -5000}])])
    assert "IMP-03" not in _codes(ctx)


def test_imp03_et_imp06_se_suppriment_quand_les_sources_sont_tronquees():
    """IMP-03 et IMP-06 s'abstiennent lorsque la liste des sources est tronquée."""
    ctx = _ctx(invoices=[_invoice(items=[
        {"id": "li1", "source_id": "e1", "amount": 45000}])])
    assert "IMP-03" in _codes(ctx)
    assert "IMP-03" not in _codes(
        ctx, skip=frozenset(ia.NEEDS_COMPLETE_SOURCES)
    )
    assert ia.NEEDS_COMPLETE_SOURCES == ("IMP-03", "IMP-06")



def test_imp04_doublons_de_reprise():
    ctx = _ctx(time_entries=[_entry("e1"), _entry("e2")])
    assert "IMP-04" in _codes(ctx)


def test_imp04_ne_confond_pas_deux_lignes_legitimes():
    ctx = _ctx(time_entries=[
        _entry("e1", description="Rédaction"),
        _entry("e2", description="Appel du client"),
    ])
    assert "IMP-04" not in _codes(ctx)


def test_imp04_ignore_les_lignes_sans_description():
    ctx = _ctx(time_entries=[_entry("e1", description=""),
                             _entry("e2", description="")])
    assert "IMP-04" not in _codes(ctx)


def test_imp04_rapproche_temps_et_debours():
    ctx = _ctx(time_entries=[_entry("e1", description="Timbre", amount=5000)],
               expenses=[_entry("x1", description="Timbre", amount=5000)])
    assert "IMP-04" in _codes(ctx)



def test_imp05_dossier_ferme_sans_date():
    ctx = _ctx(dossier={"id": "d1", "status": "fermé", "closed_date": None})
    assert "IMP-05" in _codes(ctx)
    ctx = _ctx(dossier={"id": "d1", "status": "fermé", "closed_date": "2019-12-01"})
    assert "IMP-05" not in _codes(ctx)


def test_imp06_entree_facturee_dont_la_facture_manque():
    ctx = _ctx(time_entries=[_entry("e1", invoiced=True, invoice_id="fantome")])
    assert "IMP-06" in _codes(ctx)


def test_imp06_se_tait_quand_la_facture_est_la():
    ctx = _ctx(time_entries=[_entry("e1", invoiced=True, invoice_id="i1")],
               invoices=[_invoice("i1")])
    assert "IMP-06" not in _codes(ctx)


def test_imp07_facture_encore_au_brouillon_dit_ce_que_ca_casse():
    ctx = _ctx(invoices=[_invoice(status="brouillon", imported=True)])
    findings = {f["code"]: f for f in ia.run_checks(ctx)}
    assert "IMP-07" in findings
    detail = findings["IMP-07"]["detail"]
    assert "Journal des honoraires" in detail
    assert "paiement" in detail


def test_imp07_se_tait_sur_une_facture_promue():
    assert "IMP-07" not in _codes(_ctx(invoices=[_invoice(status="payée")]))


@pytest.mark.parametrize("marks, imported", [
    ({"imported": True}, True),
    ({"imported": False, "legacy_ref": "ANC-1"}, False),
    ({"imported": False, "created_via": "mcp"}, False),
    ({"legacy_ref": "ANC-1"}, True),
    ({"legacy_ref": "  "}, False),
    ({"created_via": "mcp"}, True),
    ({"created_via": "web"}, False),
    ({}, False),
    ({"imported": "oui", "legacy_ref": "ANC-1"}, True),
])
def test_is_imported(marks, imported):
    assert ia.is_imported({"invoice_number": "2019-F014", **marks}) is imported


def test_imp07_ne_signale_que_les_factures_reprises():
    """IMP-07 ne signale que les factures issues d'une reprise, jamais un brouillon ordinaire."""
    ctx = _ctx(invoices=[
        _invoice("i1", number="2019-F014", status="brouillon", imported=True),
        _invoice("i2", number="2026-F031", status="brouillon",
                 imported=False, created_via="mcp"),
        _invoice("i3", number="2026-F030", status="brouillon",
                 created_via="web"),
        _invoice("i4", number="251601-01", status="brouillon",
                 legacy_ref="ANC-251601"),
    ])
    detail = {f["code"]: f for f in ia.run_checks(ctx)}["IMP-07"]["detail"]
    assert detail.startswith("2 facture(s) reprise(s) encore au brouillon")
    assert "2019-F014" in detail and "251601-01" in detail
    assert "2026-F031" not in detail and "2026-F030" not in detail


def test_imp07_se_tait_sur_une_facture_emise_par_create_invoice():
    ctx = _ctx(invoices=[_invoice(number="2026-F031", status="brouillon",
                                  imported=False, created_via="mcp")])
    assert "IMP-07" not in _codes(ctx)
