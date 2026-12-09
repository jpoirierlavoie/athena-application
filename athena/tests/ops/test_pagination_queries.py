"""Tests de requête pour la pagination : partage du constructeur (order_by compris)
entre lecture de page et COUNT, repli du compteur et garde anti-offset sans total."""

import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import document as m_document
    from models import dossier as m_dossier
    from models import expense as m_expense
    from models import invoice as m_invoice
    from models import partie as m_partie
    from models import time_entry as m_time
    from models import trust as m_trust

from pagination import PAGE_SIZE  # noqa: E402


class _Agg:
    def __init__(self, alias, value):
        self.alias, self.value = alias, value


class _Q:
    def __init__(self, journal, total=7):
        self.journal, self.total = journal, total

    def _etage(self, nom, *a):
        self.journal.append((nom, *a))
        return self

    def offset(self, n):
        return self._etage("offset", n)

    def limit(self, n):
        return self._etage("limit", n)

    def start_after(self, d):
        return self._etage("start_after", tuple(sorted(d)))

    def count(self, alias="n"):
        return self._etage("count", alias)

    def stream(self):
        return iter(())

    def get(self):
        return [[_Agg("n", self.total)]]


# (module, query_builder_name, page_fn, count_fn, filter_kwargs)
CAS = [
    (m_dossier, "_page_query", "list_dossiers_page", "count_dossiers_page",
     {"status_filter": "actif"}),
    (m_partie, "_page_query", "list_parties_page", "count_parties_page",
     {"role_filter": "client"}),
    (m_invoice, "_page_query", "list_invoices_page", "count_invoices_page",
     {"status_filter": "envoyée"}),
    (m_time, "_filtered_query", "list_time_entries_page",
     "count_time_entries_page", {"billable_filter": "billable"}),
    (m_expense, "_filtered_query", "list_expenses_page",
     "count_expenses_page", {"billable_filter": "non_facture"}),
    (m_document, "_landing_query", "list_documents_page",
     "count_documents_page", {"category": "pièce"}),
]

IDS = [c[2] for c in CAS]


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_the_count_and_the_page_read_share_one_query_builder(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    vus = []

    def recorder(*a, **k):
        vus.append((a, k))
        return _Q([])

    monkeypatch.setattr(mod, builder, recorder)
    getattr(mod, page_fn)(**filtres)
    getattr(mod, count_fn)(**filtres)
    assert len(vus) == 2, vus
    assert vus[0] == vus[1], vus


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_the_count_aggregates_with_the_order_by_still_applied(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    journal = []
    monkeypatch.setattr(mod, builder, lambda *a, **k: _Q(journal))
    assert getattr(mod, count_fn)(**filtres) == 7
    assert journal == [("count", "n")], journal


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_count_returns_none_on_failure_never_zero(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    def boom(*a, **k):
        raise RuntimeError("index absent")

    monkeypatch.setattr(mod, builder, boom)
    assert getattr(mod, count_fn)(**filtres) is None


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_offset_zero_emits_the_query_we_ship_today(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    journal = []
    monkeypatch.setattr(mod, builder, lambda *a, **k: _Q(journal))
    getattr(mod, page_fn)(**filtres)
    assert journal == [("limit", PAGE_SIZE + 1)], journal


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_list_at_page_applies_the_expected_offset(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    journal = []
    monkeypatch.setattr(mod, builder, lambda *a, **k: _Q(journal))
    getattr(mod, page_fn)(offset=2 * PAGE_SIZE, **filtres)
    assert journal == [("offset", 2 * PAGE_SIZE), ("limit", PAGE_SIZE + 1)], journal


@pytest.mark.parametrize("mod,builder,page_fn,count_fn,filtres", CAS, ids=IDS)
def test_offset_and_cursor_are_mutually_exclusive_and_the_refusal_ESCAPES(
    mod, builder, page_fn, count_fn, filtres, monkeypatch
):
    """La garde offset/curseur s'exécute avant le try afin de ne pas être avalée."""
    monkeypatch.setattr(mod, builder, lambda *a, **k: _Q([]))
    with pytest.raises(ValueError):
        getattr(mod, page_fn)(offset=30, cursor="Wzk5XQ", **filtres)


def test_trust_count_fails_open_while_the_page_read_fails_closed(monkeypatch):
    """La lecture de page fidéicommis échoue fermé tandis que le compteur échoue ouvert."""
    def boom(*a, **k):
        raise RuntimeError("firestore indisponible")

    monkeypatch.setattr(m_trust, "_journal_query", boom)
    assert m_trust.count_journal_page("acc") is None
    with pytest.raises(RuntimeError):
        m_trust.list_transactions_page("acc")


def test_documents_count_fails_open_while_the_page_read_fails_closed(monkeypatch):
    """La lecture de page documents échoue fermé tandis que le compteur rend None."""
    def boom(*a, **k):
        raise RuntimeError("index en construction")

    monkeypatch.setattr(m_document, "_landing_query", boom)
    assert m_document.count_documents_page("pièce") is None
    with pytest.raises(RuntimeError):
        m_document.list_documents_page("pièce")


def test_trust_shares_its_builder_and_offsets_like_the_others(monkeypatch):
    vus, journal = [], []

    def recorder(*a, **k):
        vus.append((a, k))
        return _Q(journal)

    monkeypatch.setattr(m_trust, "_journal_query", recorder)
    m_trust.list_transactions_page("acc", offset=3 * PAGE_SIZE)
    m_trust.count_journal_page("acc")
    assert vus[0] == vus[1] == (("acc",), {})
    assert journal == [("offset", 3 * PAGE_SIZE), ("limit", PAGE_SIZE + 1),
                       ("count", "n")], journal


def test_trust_refuses_a_cursor_and_an_offset_together(monkeypatch):
    monkeypatch.setattr(m_trust, "_journal_query", lambda *a, **k: _Q([]))
    with pytest.raises(ValueError):
        m_trust.list_transactions_page("acc", cursor="Wzk5XQ", offset=30)


def test_no_paged_query_is_routed_through_pipelines():
    """Firestore Pipelines applique limit avant offset : aucune requête paginée n'y passe."""
    from pathlib import Path
    racine = Path(__file__).resolve().parent.parent.parent
    fautifs = [
        f.name for f in (racine / "models").glob("*.py")
        if ".pipeline(" in f.read_text(encoding="utf-8")
    ]
    assert not fautifs, fautifs


def test_offset_is_never_pushed_into_the_mcp_handlers():
    """mcp/handlers.py pagine en Python sur fenêtre bornée, jamais via offset serveur."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent.parent / "mcp" / "handlers.py")
    assert ".offset(" not in src.read_text(encoding="utf-8")
