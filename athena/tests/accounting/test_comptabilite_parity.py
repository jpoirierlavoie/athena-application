"""Parité de câblage HTMX/OOB entre fidéicommis et administration et invariants en lecture seule du hub Comptabilité."""

import os
import re
import sys
from unittest import mock

_ATHENA = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ATHENA)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import routes.admin_ledger as _ra
    import routes.trust as _rt


def _template(name: str) -> str:
    path = os.path.join(_ATHENA, "templates", name)
    with open(path, encoding="utf-8") as f:
        return f.read()


_PAIRES = {"trust": "trust", "admin": "administration"}
_IDS = {"trust": "trust", "admin": "admin"}



def test_les_deux_rows_partials_reemettent_export_et_header_oob():
    """Les partials ``rows`` ré-émettent export et en-tête OOB hors des branches lignes/vide sous ``HX-Request``."""
    for cle, rep in _PAIRES.items():
        src = _template(f"{rep}/_transaction_rows.html")
        prefix = _IDS[cle]
        # Vérifier hx-swap-oob sur la même balise que l'id cible afin d'éviter une injection en ligne.
        assert re.search(
            rf'<div id="{prefix}-export"[^>]*hx-swap-oob="true"', src
        ), rep
        assert re.search(
            rf'<div id="{prefix}-header"[^>]*hx-swap-oob="true"', src
        ), rep
        assert "request.headers.get('HX-Request')" in src, rep


def test_les_deux_rows_partials_paginent_et_signalent_la_troncature():
    """Les deux journaux paginent les plus récentes d'abord dans le partial et signalent toute troncature."""
    for cle, rep in _PAIRES.items():
        src = _template(f"{rep}/_transaction_rows.html")
        assert '{% include "components/pagination.html" %}' in src, rep
        assert "{% if truncated %}" in src, rep
        assert "les écritures les plus récentes de la période" in src, rep


def test_les_deux_selects_de_compte_portent_hx_include():
    """Changer de compte doit conserver les filtres actifs via ``hx-include``."""
    for cle, rep in _PAIRES.items():
        src = _template(f"{rep}/list.html")
        for line in src.splitlines():
            if 'name="account_id"' in line and "hx-get" in line:
                assert "hx-include" in line, rep
                break
        else:
            raise AssertionError(f"account select not found: {rep}")


def test_les_deux_pages_ancrent_header_et_export():
    for cle, rep in _PAIRES.items():
        src = _template(f"{rep}/list.html")
        prefix = _IDS[cle]
        assert f'id="{prefix}-header"' in src, rep
        assert f'id="{prefix}-export"' in src, rep
        assert f'hx-target="#{prefix}-rows"' in src, rep


def test_les_deux_forms_de_compte_figent_le_type_en_edition():
    """Le formulaire d'édition fige ``account_type`` puisque ``update_account`` l'écarte."""
    for rep in _PAIRES.values():
        src = _template(f"{rep}/account_form.html")
        assert "{% if account and account.id %}" in src, rep
        assert "disabled" in src, rep


def test_les_deux_details_de_compte_preselectionnent_la_conciliation():
    for cle, rep in _PAIRES.items():
        src = _template(f"{rep}/account_detail.html")
        assert "reconciliation_new', account_id=account.id" in src, rep


def test_les_deux_labels_publient_les_memes_cles_jinja():
    """Les deux modules publient un tronc commun de clés de libellés Jinja."""
    tronc = {
        "account_type_labels", "account_status_labels", "valid_account_types",
        "reconciliation_status_labels", "direction_labels", "method_labels",
        "tx_status_labels", "valid_methods", "valid_tx_statuses", "today",
    }
    trust_keys = set(_rt._labels().keys())
    admin_keys = set(_ra._labels().keys())
    assert tronc <= trust_keys, tronc - trust_keys
    assert tronc <= admin_keys, tronc - admin_keys



def test_base_html_ne_pointe_que_le_hub():
    src = _template("base.html")
    assert src.count('href="/comptabilite"') == 2
    assert "/administration" not in src
    assert "/fideicommis" not in src


def test_le_hub_reste_sans_chemin_en_dur_et_sans_script():
    src = _template("comptabilite/index.html")
    assert "/fideicommis" not in src
    assert "/administration" not in src
    assert "<script" not in src
    assert "hx-" not in src
    assert "=>" not in src


def test_le_hub_n_a_aucune_route_d_ecriture():
    path = os.path.join(_ATHENA, "routes", "comptabilite.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    assert not re.search(r"methods\s*=", src)
    for verbe in ("create_", "update_", "delete_", "reverse_", "clear_"):
        assert verbe not in src, verbe


def test_le_hub_ne_lit_que_les_deux_instantanes():
    """Le hub ne doit exécuter aucune requête Firestore au-delà des deux instantanés de cabinet."""
    path = os.path.join(_ATHENA, "routes", "comptabilite.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    allowed = {
        "trust.get_firm_trust_snapshot", "al.get_firm_admin_snapshot",
        "trust.ACCOUNT_TYPE_LABELS", "al.ACCOUNT_TYPE_LABELS",
    }
    used = set(re.findall(r"\b(?:trust|al)\.\w+", src))
    assert used <= allowed, used - allowed



def test_le_predicat_de_retard_lit_l_horloge_de_montreal():
    """Le prédicat de retard lit le calendrier de Montréal (``today_mtl``) afin que le soir UTC ne décale pas l'échéance."""
    from datetime import datetime, timezone

    instant = datetime(2026, 7, 30, 1, 0, tzinfo=timezone.utc)
    last = datetime(2026, 5, 31, tzinfo=timezone.utc)
    for mod in (_rt.trust, _ra.al):
        assert mod._reconciliation_overdue(last, instant) is False, mod.__name__


def test_un_compte_ferme_n_est_jamais_en_retard(monkeypatch):
    """Un compte fermé ne peut jamais être marqué en conciliation en retard."""
    ferme = {
        "id": "x1", "name": "Ancien compte", "status": "fermé",
        "book_balance": 0, "bank_balance": 0, "ledger_balance": 0,
        "account_type": "général", "created_at": None,
        "institution": "", "account_number_last4": "",
    }
    monkeypatch.setattr(_rt.trust, "list_accounts",
                        lambda status=None: [dict(ferme)])
    monkeypatch.setattr(_rt.trust, "list_reconciliations", lambda aid=None: [])
    monkeypatch.setattr(_rt.trust, "list_outstanding", lambda aid, as_of=None: [])
    monkeypatch.setattr(_rt.trust, "list_in_transit", lambda aid, as_of=None: [])
    snap = _rt.trust.get_firm_trust_snapshot()
    assert snap["accounts"][0]["reconciliation_overdue"] is False
    assert snap["reconciliation_overdue"] is False

    monkeypatch.setattr(_ra.al, "list_accounts",
                        lambda status=None: [dict(ferme, account_type="opérations")])
    monkeypatch.setattr(_ra.al, "list_reconciliations", lambda aid=None: [])
    snap = _ra.al.get_firm_admin_snapshot()
    assert snap["accounts"][0]["reconciliation_overdue"] is False
    assert snap["reconciliation_overdue"] is False
