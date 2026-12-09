"""Tests purs des prédicats du rapport de couverture (mcp/coverage.py) sur
dictionnaires : protocole, significations par partie adverse et déontologie."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# Must remain importable without models or Firestore client.
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from mcp import coverage  # noqa: E402


def _ctx(*, active=(), protocols=None, clients=(), missing=()):
    return {
        "active_protocol_dossiers": set(active),
        "active_protocols_by_dossier": protocols or {},
        "clients_of": lambda v: list(clients),
        "missing_clients_of": lambda v: list(missing),
    }


def _d(**over):
    view = {
        "id": "d1", "file_number": "2026-001", "title": "T", "status": "actif",
        "forum_type": "judiciaire", "tribunal": "Cour supérieure",
        "court_file_number": "500-05-123456-241",
        "action": "REC-01", "action_a_valider": False,
        "valeur_cents": 1000000, "prescription_status": "courante",
        "opposing_parties": [], "significations": [], "client_ids": [],
    }
    view.update(over)
    return view


def _codes(view, ctx, **kw):
    return {f["code"] for f in coverage.run_checks(view, ctx, **kw)}



def test_protocole_absent_sur_une_instance_liee():
    assert "PROTO_ABSENT" in _codes(_d(), _ctx())
    assert "PROTO_ABSENT" not in _codes(_d(), _ctx(active=["d1"]))


def test_pas_de_protocole_attendu_sans_numero_de_cour():
    codes = _codes(_d(court_file_number=""), _ctx())
    assert "PROTO_ABSENT" not in codes
    assert "NO_COUR_ABSENT" in codes


def test_forum_non_judiciaire_echappe_aux_obligations_du_cpc():
    for forum in ("administratif", "federal", "prejudiciaire"):
        codes = _codes(_d(forum_type=forum, court_file_number=""), _ctx())
        assert "PROTO_ABSENT" not in codes, forum
        assert "NO_COUR_ABSENT" not in codes, forum
        assert "SIGN_ABSENTE" not in codes, forum


def test_regime_inadequat_signale_le_type_et_le_tribunal():
    ctx = _ctx(active=["d1"],
               protocols={"d1": {"protocol_type": "cq_simplifié",
                                 "regime_mismatch": True}})
    findings = coverage.run_checks(_d(), ctx)
    proto = [f for f in findings if f["code"] == "PROTO_REGIME"]
    assert proto and "cq_simplifié" in proto[0]["detail"]
    assert "Cour supérieure" in proto[0]["detail"]



def test_signification_absente_quand_il_y_a_des_adverses():
    view = _d(opposing_parties=[{"id": "p1"}, {"id": "p2"}])
    assert "SIGN_ABSENTE" in _codes(view, _ctx())
    assert "SIGN_ABSENTE" not in _codes(_d(), _ctx())


def test_signification_partielle_compte_les_parties_adverses():
    view = _d(
        opposing_parties=[{"id": "p1"}, {"id": "p2"}],
        significations=[{"partie_id": "p1", "superseded_by": ""}],
    )
    codes = _codes(view, _ctx())
    assert "SIGN_PARTIELLE" in codes
    assert "SIGN_ABSENTE" not in codes


def test_toutes_signifiees_ne_signale_rien():
    view = _d(
        opposing_parties=[{"id": "p1"}, {"id": "p2"}],
        significations=[{"partie_id": "p1", "superseded_by": ""},
                        {"partie_id": "p2", "superseded_by": ""}],
    )
    codes = _codes(view, _ctx())
    assert "SIGN_PARTIELLE" not in codes and "SIGN_ABSENTE" not in codes


def test_une_signification_remplacee_ne_compte_pas():
    view = _d(
        opposing_parties=[{"id": "p1"}],
        significations=[{"partie_id": "p1", "superseded_by": "sig-2"}],
    )
    assert coverage.operative_significations(view) == set()
    assert "SIGN_PARTIELLE" not in _codes(view, _ctx())
    assert "SIGN_ABSENTE" not in _codes(view, _ctx())


def test_une_signification_au_propre_client_ne_masque_pas_un_defendeur():
    """Signifier son propre client ne masque pas un défendeur non signifié."""
    view = _d(
        opposing_parties=[{"id": "adv1"}],
        significations=[{"partie_id": "client1", "superseded_by": ""}],
    )
    assert coverage.operative_significations(view) == set()
    assert "SIGN_PARTIELLE" not in _codes(view, _ctx())



def test_identifie_compte_comme_decide():
    """« identifié » et l'ancien statut « exempté » comptent comme décidés (art. 13-14 vs 20-21)."""
    identifie = {"identity_verified": "identifié", "conflict_check": "vérifié"}
    assert "IDENTITE_NON_VERIFIEE" not in _codes(_d(), _ctx(clients=[identifie]))
    exempte_herite = {"identity_verified": "exempté", "conflict_check": "vérifié"}
    assert "IDENTITE_NON_VERIFIEE" not in _codes(
        _d(), _ctx(clients=[exempte_herite]))
    non_verifie = {"identity_verified": "non_vérifié", "conflict_check": "vérifié"}
    assert "IDENTITE_NON_VERIFIEE" in _codes(_d(), _ctx(clients=[non_verifie]))


def test_conflit_detecte_compte_comme_decide():
    detecte = {"identity_verified": "vérifié", "conflict_check": "conflit_détecté"}
    assert "CONFLIT_NON_VERIFIE" not in _codes(_d(), _ctx(clients=[detecte]))


def test_client_introuvable_est_un_manquement_a_part():
    codes = _codes(_d(client_ids=["p9"]), _ctx(clients=[], missing=["p9"]))
    assert "CLIENT_INTROUVABLE" in codes
    assert "CONFLIT_NON_VERIFIE" not in codes
    assert "IDENTITE_NON_VERIFIEE" not in codes



def test_valeur_zero_est_une_valeur():
    assert "VALEUR_ABSENTE" not in _codes(_d(valeur_cents=0), _ctx())
    assert "VALEUR_ABSENTE" in _codes(_d(valeur_cents=None), _ctx())


def test_prejudiciaire_est_un_numero_manquant_pas_un_numero():
    assert "NO_COUR_ABSENT" in _codes(_d(court_file_number="Préjudiciaire"), _ctx())
    assert "NO_COUR_ABSENT" not in _codes(_d(), _ctx())


def test_prescription_a_verifier_et_taxonomie():
    assert "PRESCRIPTION_A_VERIFIER" in _codes(
        _d(prescription_status="a_verifier"), _ctx())
    for ok in ("courante", "interrompue", "echue", "imprescriptible"):
        assert "PRESCRIPTION_A_VERIFIER" not in _codes(
            _d(prescription_status=ok), _ctx()), ok
    assert "TAXONOMIE_A_VALIDER" in _codes(_d(action_a_valider=True), _ctx())



def test_skip_retire_vraiment_le_controle():
    view = _d(valeur_cents=None)
    assert "VALEUR_ABSENTE" in _codes(view, _ctx())
    assert "VALEUR_ABSENTE" not in _codes(
        view, _ctx(), skip=frozenset({"VALEUR_ABSENTE"}))


def test_un_dossier_sain_ne_produit_rien():
    view = _d(client_ids=["p1"])
    clean = {"identity_verified": "vérifié", "conflict_check": "vérifié"}
    assert coverage.run_checks(view, _ctx(active=["d1"], clients=[clean])) == []


def test_chaque_detail_renvoie_a_l_application_jamais_au_connecteur():
    """Les constats observent l'état sans promettre d'action du connecteur."""
    view = _d(court_file_number="", valeur_cents=None, action_a_valider=True,
              prescription_status="a_verifier",
              opposing_parties=[{"id": "p1"}], client_ids=["p9"])
    ctx = _ctx(clients=[{"identity_verified": "non_vérifié",
                         "conflict_check": "non_vérifié"}], missing=["p9"])
    findings = coverage.run_checks(view, ctx)
    assert findings
    for f in findings:
        assert f["detail"], f["code"]
        lowered = f["detail"].lower()
        for forbidden in ("je vais", "je peux", "créons", "j'ai créé"):
            assert forbidden not in lowered, (f["code"], f["detail"])


def test_chaque_detail_nomme_l_outil_du_connecteur_a_cote_de_l_application():
    """L'application est nommée d'abord, l'outil MCP ensuite (avec sa limite pour le KYC)."""
    served_one = [{"partie_id": "a1"}]
    cases = {
        "PROTO_ABSENT": (_d(), _ctx(),
                         ("dans l'application", "create_protocol")),
        "PROTO_REGIME": (
            _d(), _ctx(active=["d1"], protocols={"d1": {
                "protocol_type": "cq_simplifié", "regime_mismatch": True}}),
            ("dans l'application", "update_protocol", "create_protocol")),
        "SIGN_ABSENTE": (_d(opposing_parties=[{"id": "a1"}]), _ctx(),
                         ("dans l'application", "record_signification")),
        "SIGN_PARTIELLE": (
            _d(opposing_parties=[{"id": "a1"}, {"id": "a2"}],
               significations=served_one), _ctx(),
            ("dans l'application", "record_signification")),
        "PRESCRIPTION_A_VERIFIER": (
            _d(prescription_status="a_verifier"), _ctx(),
            ("dans l'application", "complete_dossier", "update_dossier")),
        "CONFLIT_NON_VERIFIE": (
            _d(client_ids=["p1"]),
            _ctx(clients=[{"identity_verified": "vérifié",
                           "conflict_check": "non_vérifié"}]),
            ("fiche", "record_kyc_status", "reste alors ouverte")),
        "IDENTITE_NON_VERIFIEE": (
            _d(client_ids=["p1"]),
            _ctx(clients=[{"identity_verified": "non_vérifié",
                           "conflict_check": "vérifié"}]),
            ("fiche", "record_kyc_status", "reste alors ouverte")),
    }
    for code, (view, ctx, fragments) in cases.items():
        detail = _finding(view, ctx, code)["detail"]
        for fragment in fragments:
            assert fragment in detail, (code, fragment, detail)
        assert detail.index(fragments[0]) < detail.index(fragments[1]), code
    kyc_detail = _finding(*cases["IDENTITE_NON_VERIFIEE"][:2],
                          "IDENTITE_NON_VERIFIEE")["detail"]
    assert "que l'inscrire présumée" in kyc_detail


def test_le_registre_est_coherent():
    codes = [c[0] for c in coverage.CHECKS]
    assert len(codes) == len(set(codes))
    assert set(coverage.ALL_CODES) == set(codes) | set(coverage.CROSS_SCOPE_CODES)
    for code in coverage.ALL_CODES:
        assert code in coverage.SEVERITY_BY_CODE, code
        assert code in coverage.LABEL_BY_CODE, code
        assert coverage.SEVERITY_BY_CODE[code] in (
            coverage.MANQUEMENT, coverage.SIGNALEMENT), code


def test_les_deux_controles_deontologiques_sont_des_manquements():
    for code in ("CONFLIT_NON_VERIFIE", "IDENTITE_NON_VERIFIEE"):
        assert coverage.SEVERITY_BY_CODE[code] == coverage.MANQUEMENT



def _client(**over):
    base = {"identity_verified": "vérifié", "conflict_check": "vérifié"}
    base.update(over)
    return base


_PRESUMED_ID = dict(identity_verified_source="mcp",
                    identity_verified_confirmed_at=None)
_PRESUMED_CC = dict(conflict_check_source="mcp",
                    conflict_check_confirmed_at=None)


def _finding(view, ctx, code):
    return next(f for f in coverage.run_checks(view, ctx) if f["code"] == code)


def test_a_presumed_identity_keeps_the_check_open_and_says_why():
    """Une inscription présumée par le connecteur laisse le contrôle déontologique ouvert."""
    view = _d(client_ids=["p1"])
    ctx = _ctx(active=["d1"], clients=[_client(**_PRESUMED_ID)])
    finding = _finding(view, ctx, "IDENTITE_NON_VERIFIEE")
    assert "Dont 1 inscrite(s) par Claude" in finding["detail"]
    assert "CONFLIT_NON_VERIFIE" not in _codes(view, ctx)


def test_a_presumed_conflict_check_keeps_the_check_open():
    ctx = _ctx(active=["d1"], clients=[
        _client(conflict_check="conflit_détecté", **_PRESUMED_CC),
        _client(conflict_check="non_vérifié"),
    ])
    finding = _finding(_d(client_ids=["p1", "p2"]), ctx, "CONFLIT_NON_VERIFIE")
    assert finding["detail"].startswith(
        "Vérification des conflits non faite pour 2 client(s).")
    assert "Dont 1 inscrite(s) par Claude" in finding["detail"]


def test_a_presumed_detected_conflict_is_named_never_only_non_faite():
    """Un conflit détecté présumé reste nommé explicitement plutôt que simplement non fait."""
    ctx = _ctx(active=["d1"], clients=[
        _client(conflict_check="conflit_détecté", **_PRESUMED_CC),
        _client(conflict_check="vérifié", **_PRESUMED_CC),
    ])
    finding = _finding(_d(client_ids=["p1", "p2"]), ctx, "CONFLIT_NON_VERIFIE")
    assert "Dont 2 inscrite(s) par Claude" in finding["detail"]
    assert "1 signale(nt) un CONFLIT D'INTÉRÊTS DÉTECTÉ" in finding["detail"]

    only_verified = _ctx(active=["d1"], clients=[
        _client(conflict_check="vérifié", **_PRESUMED_CC)])
    finding = _finding(_d(client_ids=["p1"]), only_verified,
                       "CONFLIT_NON_VERIFIE")
    assert "DÉTECTÉ" not in finding["detail"]


def test_a_confirmed_inscription_closes_the_check():
    confirmed = _client(identity_verified="identifié",
                        identity_verified_source="mcp",
                        identity_verified_confirmed_at="2026-09-28")
    assert "IDENTITE_NON_VERIFIEE" not in _codes(
        _d(client_ids=["p1"]), _ctx(active=["d1"], clients=[confirmed]))


def test_a_lawyer_decided_check_has_no_presumed_clause():
    ctx = _ctx(clients=[_client(identity_verified="non_vérifié")])
    finding = _finding(_d(client_ids=["p1"]), ctx, "IDENTITE_NON_VERIFIEE")
    assert "Claude" not in finding["detail"]


def test_the_decided_tuples_are_the_kyc_module_s():
    from utils import kyc

    assert coverage.IDENTITY_DECIDED == kyc.DECIDED[kyc.FIELD_IDENTITY]
    assert coverage.CONFLICT_DECIDED == kyc.DECIDED[kyc.FIELD_CONFLICT]


def test_coverage_still_imports_no_model():
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(coverage.__file__).read_text(encoding="utf-8"))
    imported = {
        (n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    } | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
         for a in n.names}
    assert not {m for m in imported if m == "models" or m.startswith("models.")}



def test_le_detail_d_identite_nomme_identifie_ou_verifie_jamais_exempte():
    """Le détail d'identité affiche « Identité à faire » et nomme « identifié » ou « vérifié »."""
    ctx = _ctx(clients=[_client(identity_verified="non_vérifié"),
                        _client(identity_verified="non_vérifié")])
    detail = _finding(_d(client_ids=["p1", "p2"]), ctx,
                      "IDENTITE_NON_VERIFIEE")["detail"]
    assert detail.startswith(
        "Identité à faire pour 2 client(s) : « Identifié » ou « Vérifié » "
        "se consigne dans la fiche."), detail
    assert "exempt" not in detail.lower()
    assert "record_kyc_status" in detail


def test_le_libelle_devient_identite_a_faire_mais_le_code_reste():
    """Le libellé suit la fiche mais le code IDENTITE_NON_VERIFIEE reste stable pour les appelants."""
    assert coverage.LABEL_BY_CODE["IDENTITE_NON_VERIFIEE"] == "Identité à faire"
    (entry,) = [c for c in coverage.CHECKS if c[0] == "IDENTITE_NON_VERIFIEE"]
    assert entry[1] == coverage.MANQUEMENT and entry[4] == "kyc"
    assert "IDENTITE_NON_VERIFIEE" in coverage.ALL_CODES
    finding = _finding(
        _d(client_ids=["p1"]),
        _ctx(clients=[_client(identity_verified="non_vérifié")]),
        "IDENTITE_NON_VERIFIEE")
    assert finding["label"] == "Identité à faire"
    assert finding["severity"] == coverage.MANQUEMENT
