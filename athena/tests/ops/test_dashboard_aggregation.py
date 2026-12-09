"""Pure-logic tests for dashboard aggregations, rounding, prescription cutoffs,
and collection-group parent joins with Firestore stubs."""

import importlib
import importlib.util
import os
import sys
import types
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


# Stub optional GCP/icalendar deps when running outside the full venv.


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _install_stub(name: str, module: types.ModuleType) -> None:
    parts = name.split(".")
    for i in range(1, len(parts)):
        pkg = ".".join(parts[:i])
        if pkg in sys.modules:
            continue
        if _module_available(pkg):
            importlib.import_module(pkg)
            continue
        pkg_module = types.ModuleType(pkg)
        pkg_module.__path__ = []
        sys.modules[pkg] = pkg_module
        if i > 1:
            setattr(sys.modules[".".join(parts[: i - 1])], parts[i - 1], pkg_module)
    sys.modules[name] = module
    if len(parts) > 1:
        setattr(sys.modules[".".join(parts[:-1])], parts[-1], module)


if not _module_available("google.cloud.firestore"):
    _firestore_stub = types.ModuleType("google.cloud.firestore")

    class _StubQuery:
        ASCENDING = "ASCENDING"
        DESCENDING = "DESCENDING"

    _firestore_stub.Client = mock.MagicMock(name="firestore.Client")
    _firestore_stub.Query = _StubQuery
    _firestore_stub.Transaction = type("Transaction", (), {})
    _firestore_stub.transactional = lambda func: func
    _install_stub("google.cloud.firestore", _firestore_stub)

if not _module_available("google.cloud.firestore_v1.base_query"):
    _base_query_stub = types.ModuleType("google.cloud.firestore_v1.base_query")

    class _StubFieldFilter:
        def __init__(self, field_path: str, op_string: str, value: object = None):
            self.field_path = field_path
            self.op_string = op_string
            self.value = value

    _base_query_stub.FieldFilter = _StubFieldFilter
    _install_stub("google.cloud.firestore_v1.base_query", _base_query_stub)

if not _module_available("icalendar"):
    _install_stub("icalendar", types.ModuleType("icalendar"))

if not _module_available("firebase_admin"):
    _fa_stub = types.ModuleType("firebase_admin")
    _fa_stub.__path__ = []
    _fa_auth_stub = types.ModuleType("firebase_admin.auth")
    _install_stub("firebase_admin", _fa_stub)
    _install_stub("firebase_admin.auth", _fa_auth_stub)


# Patch firestore.Client before import (models/__init__.py builds db at import).
with mock.patch("google.cloud.firestore.Client"):
    import models.admin_ledger as admin_ledger_model
    import models.dossier as dossier_model
    import models.expense as expense_model
    import models.full_reads as full_reads
    import models.hearing as hearing_model
    import models.invoice as invoice_model
    import models.protocol as protocol_model
    import models.task as task_model
    import models.time_entry as time_entry_model
    import models.trust as trust_model
    import routes.dashboard as dashboard


UTC = timezone.utc
NOW = datetime(2026, 6, 11, 12, 0, tzinfo=UTC)



class _AggResult:
    def __init__(self, alias: str, value: float):
        self.alias = alias
        self.value = value


class _ChainQueryStub:
    """Chainable query/aggregation stub returning canned results."""

    def __init__(self, get_result: list | None = None, stream_result: list | None = None):
        self._get_result = get_result if get_result is not None else []
        self._stream_result = stream_result if stream_result is not None else []
        self.calls: list[tuple] = []

    def get(self, *args, **kwargs):
        self.calls.append(("get", args, kwargs))
        return self._get_result

    def stream(self, *args, **kwargs):
        self.calls.append(("stream", args, kwargs))
        return iter(self._stream_result)

    def __getattr__(self, name: str):
        def _chain(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self

        return _chain


class _ExplodingDb:
    def collection(self, *args, **kwargs):
        raise RuntimeError("firestore unavailable")

    def collection_group(self, *args, **kwargs):
        raise RuntimeError("firestore unavailable")

    def get_all(self, *args, **kwargs):
        raise RuntimeError("firestore unavailable")


class _FakeRef:
    def __init__(self, ref_id: str, parent: "_FakeRef | None" = None):
        self.id = ref_id
        self.parent = parent


class _FakeSnap:
    def __init__(self, data: dict | None, reference: _FakeRef | None = None,
                 exists: bool = True, snap_id: str = ""):
        self._data = data
        self.reference = reference
        self.exists = exists
        self.id = snap_id or (reference.id if reference else "")

    def to_dict(self) -> dict | None:
        return self._data


def _step_snap(step: dict, protocol_id: str) -> _FakeSnap:
    proto_ref = _FakeRef(protocol_id)
    steps_col = _FakeRef("steps", parent=proto_ref)
    return _FakeSnap(step, reference=_FakeRef(step.get("id", "step"), parent=steps_col))


class _FakeProtocolDb:
    def __init__(self, step_snaps: list, protocols: dict):
        self._step_snaps = step_snaps
        self._protocols = protocols
        self.get_all_calls: list[list[str]] = []

    def collection_group(self, name: str) -> _ChainQueryStub:
        assert name == "steps"
        return _ChainQueryStub(stream_result=self._step_snaps)

    def get_all(self, refs: list) -> list:
        self.get_all_calls.append([r.id for r in refs])
        out = []
        for ref in refs:
            data = self._protocols.get(ref.id)
            out.append(_FakeSnap(data, exists=data is not None, snap_id=ref.id))
        return out



def test_aggregation_values_nested_lists():
    results = [[_AggResult("hours", 7.5), _AggResult("amount", 187500)]]
    assert time_entry_model._aggregation_values(results) == {
        "hours": 7.5,
        "amount": 187500,
    }


def test_aggregation_values_flat_list_tolerated():
    results = [_AggResult("open", 4)]
    assert dossier_model._aggregation_values(results) == {"open": 4}


def test_aggregation_values_empty():
    assert invoice_model._aggregation_values([]) == {}



def test_unbilled_totals_rounding_and_coercion(monkeypatch):
    stub = _ChainQueryStub(
        get_result=[[_AggResult("hours", 12.34), _AggResult("amount", 45678.0)]]
    )
    monkeypatch.setattr(time_entry_model, "db", stub)
    totals = time_entry_model.get_unbilled_totals()
    assert totals == {"hours": 12.3, "amount": 45678}
    assert isinstance(totals["hours"], float)
    assert isinstance(totals["amount"], int)


def test_unbilled_totals_empty_aggregation_defaults_to_zero(monkeypatch):
    monkeypatch.setattr(time_entry_model, "db", _ChainQueryStub(get_result=[]))
    assert time_entry_model.get_unbilled_totals() == {"hours": 0.0, "amount": 0}


def test_unbilled_totals_failure_returns_safe_default(monkeypatch):
    monkeypatch.setattr(time_entry_model, "db", _ExplodingDb())
    assert time_entry_model.get_unbilled_totals() == {"hours": 0.0, "amount": 0}



def test_count_open_coerces_to_int(monkeypatch):
    stub = _ChainQueryStub(get_result=[[_AggResult("open", 3.0)]])
    monkeypatch.setattr(dossier_model, "db", stub)
    result = dossier_model.count_open()
    assert result == 3
    assert isinstance(result, int)


def test_count_open_failure_returns_zero(monkeypatch):
    monkeypatch.setattr(dossier_model, "db", _ExplodingDb())
    assert dossier_model.count_open() == 0


def _invoice_rows(monkeypatch, rows: list[dict]) -> _ChainQueryStub:
    stub = _ChainQueryStub(stream_result=[
        _FakeSnap(dict(row), snap_id=f"inv{i}") for i, row in enumerate(rows)])
    monkeypatch.setattr(invoice_model, "db", stub)
    return stub


def test_outstanding_total_sums_the_LIVE_balance(monkeypatch):
    """Sum live balance (amount_due - amount_paid) in Python rather than frozen amount_due."""
    _invoice_rows(monkeypatch, [
        {"status": "envoyée", "amount_due": 114975, "amount_paid": 0},
        {"status": "envoyée", "amount_due": 200000, "amount_paid": 50000},
        {"status": "en_retard", "amount_due": 100000, "amount_paid": 100000},
    ])
    result = invoice_model.get_outstanding_total()
    assert result == 114975 + 150000 + 0
    assert isinstance(result, int)


def test_outstanding_total_ignores_the_unissued(monkeypatch):
    _invoice_rows(monkeypatch, [
        {"status": status, "amount_due": 1000, "amount_paid": 0}
        for status in invoice_model.VALID_STATUSES])
    assert invoice_model.get_outstanding_totals() == {"envoyée": 1000, "en_retard": 1000}
    assert invoice_model.get_outstanding_total() == 2000


def test_outstanding_total_failure_returns_zero(monkeypatch, caplog):
    monkeypatch.setattr(invoice_model, "db", _ExplodingDb())
    with caplog.at_level("WARNING", logger=invoice_model.logger.name):
        assert invoice_model.get_outstanding_total() == 0
    assert [r.getMessage() for r in caplog.records] == [
        "get_outstanding_totals: failed: RuntimeError"]


def test_outstanding_totals_sum_the_live_balance_per_issued_status(monkeypatch):
    """Compute per-status outstanding totals in _ISSUED_STATUSES order."""
    _invoice_rows(monkeypatch, [
        {"status": "envoyée", "amount_due": 114975, "amount_paid": 0},
        {"status": "envoyée", "amount_due": 80000, "amount_paid": 30000},
        {"status": "en_retard", "amount_due": 57490, "amount_paid": 7490},
        {"status": "payée", "amount_due": 20000, "amount_paid": 0},
    ])
    totals = invoice_model.get_outstanding_totals()
    assert totals == {"envoyée": 164975, "en_retard": 50000}
    assert list(totals) == list(invoice_model._ISSUED_STATUSES)
    assert all(type(v) is int for v in totals.values())


def test_outstanding_totals_come_from_one_strict_read(monkeypatch):
    """Single strict read serves all statuses so one status cannot silently degrade to 0."""
    stub = _invoice_rows(monkeypatch, [
        {"status": "envoyée", "amount_due": 500, "amount_paid": 0},
        {"status": "en_retard", "amount_due": 700, "amount_paid": 0}])

    def _fail_open_reader(*_a, **_kw):
        raise AssertionError("the sums read through list_invoices, which fails open")

    monkeypatch.setattr(invoice_model, "list_invoices", _fail_open_reader)
    assert invoice_model.get_outstanding_totals() == {"envoyée": 500, "en_retard": 700}
    assert [call[0] for call in stub.calls].count("stream") == 1


def test_outstanding_total_is_the_sum_of_the_per_status_totals(monkeypatch):
    class _NoRead:
        def collection(self, *_a, **_kw):
            raise AssertionError("get_outstanding_total read the store itself")

    monkeypatch.setattr(invoice_model, "get_outstanding_totals",
                        lambda: {"envoyée": 1234, "en_retard": 5678})
    monkeypatch.setattr(invoice_model, "db", _NoRead())
    assert invoice_model.get_outstanding_total() == 6912


class _FailingStream(_ChainQueryStub):
    def stream(self, *args, **kwargs):
        raise RuntimeError("stream failed near '1 234,56'")


@pytest.mark.parametrize("case", ["a-failed-read", "a-truncated-read", "a-corrupt-amount"])
def test_outstanding_totals_fail_open_to_zero(monkeypatch, caplog, case):
    """Fail-open display totals reset all statuses to 0 on read/truncation/corrupt errors."""
    rows = [{"status": "envoyée", "amount_due": 500, "amount_paid": 0},
            {"status": "en_retard", "amount_due": 700, "amount_paid": 0}]
    if case == "a-failed-read":
        monkeypatch.setattr(invoice_model, "db", _FailingStream())
        expected = "RuntimeError"
    elif case == "a-truncated-read":
        _invoice_rows(monkeypatch, rows)
        monkeypatch.setattr(full_reads, "FULL_READ_CAP", 1)
        expected = "TruncatedRead"
    else:
        _invoice_rows(monkeypatch, [
            *rows, {"status": "en_retard", "amount_due": "1 234,56", "amount_paid": 0}])
        expected = "UnreadableAmount"
    with caplog.at_level("WARNING", logger=invoice_model.logger.name):
        assert invoice_model.get_outstanding_totals() == {"envoyée": 0, "en_retard": 0}
        assert invoice_model.get_outstanding_total() == 0
    messages = [r.getMessage() for r in caplog.records]
    assert messages == [f"get_outstanding_totals: failed: {expected}"] * 2
    assert not any("1 234,56" in m for m in messages)



def test_list_urgent_tasks_maps_documents(monkeypatch):
    docs = [
        {"id": "t1", "title": "A", "due_date": NOW + timedelta(days=1)},
        {"id": "t2", "title": "B", "due_date": NOW + timedelta(days=2)},
    ]
    stub = _ChainQueryStub(stream_result=[_FakeSnap(d, snap_id=d["id"]) for d in docs])
    monkeypatch.setattr(task_model, "db", stub)
    assert task_model.list_urgent_tasks(NOW + timedelta(days=14)) == docs


def test_list_urgent_tasks_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(task_model, "db", _ExplodingDb())
    assert task_model.list_urgent_tasks(NOW) == []


def test_list_hearings_in_range_maps_documents(monkeypatch):
    docs = [{"id": "h1", "start_datetime": NOW + timedelta(days=1)}]
    stub = _ChainQueryStub(stream_result=[_FakeSnap(d, snap_id=d["id"]) for d in docs])
    monkeypatch.setattr(hearing_model, "db", stub)
    assert hearing_model.list_hearings_in_range(NOW, NOW + timedelta(days=7)) == docs


def test_list_hearings_in_range_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(hearing_model, "db", _ExplodingDb())
    assert hearing_model.list_hearings_in_range(NOW, NOW + timedelta(days=7)) == []



def test_prescription_alerts_migrates_legacy_parties(monkeypatch):
    legacy = {
        "id": "d1",
        "client_id": "p1",
        "client_name": "Client X",
        "prescription_date": NOW + timedelta(days=5),
    }
    stub = _ChainQueryStub(stream_result=[_FakeSnap(legacy, snap_id="d1")])
    monkeypatch.setattr(dossier_model, "db", stub)
    alerts = dossier_model.list_prescription_alerts(NOW + timedelta(days=60))
    assert len(alerts) == 1
    assert alerts[0]["clients"] == [{
        "id": "p1", "name": "Client X",
        "roles": [], "avocat_id": "", "avocat_name": "",
    }]
    assert alerts[0]["client_ids"] == ["p1"]


def test_prescription_alerts_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(dossier_model, "db", _ExplodingDb())
    assert dossier_model.list_prescription_alerts(NOW) == []



def _alerte(id_, **over) -> dict:
    base = {"id": id_, "prescription_date": NOW + timedelta(days=5)}
    base.update(over)
    return base


def test_une_prise_d_action_tait_l_alerte(monkeypatch):
    stub = _ChainQueryStub(stream_result=[
        _FakeSnap(_alerte("d1"), snap_id="d1"),
        _FakeSnap(_alerte("d2", prise_action_date=NOW - timedelta(days=2)),
                  snap_id="d2"),
    ])
    monkeypatch.setattr(dossier_model, "db", stub)
    alertes = dossier_model.list_prescription_alerts(NOW + timedelta(days=60))
    assert [a["id"] for a in alertes] == ["d1"]


def test_un_dossier_herite_sans_la_cle_reste_alerte(monkeypatch):
    """Filter prise_action in Python because Firestore where == None misses absent keys."""
    herite = {"id": "d1", "prescription_date": NOW + timedelta(days=5)}
    assert "prise_action_date" not in herite
    stub = _ChainQueryStub(stream_result=[_FakeSnap(herite, snap_id="d1")])
    monkeypatch.setattr(dossier_model, "db", stub)
    assert len(dossier_model.list_prescription_alerts(NOW + timedelta(days=60))) == 1


def test_vider_la_date_reveille_l_alerte(monkeypatch):
    stub = _ChainQueryStub(stream_result=[
        _FakeSnap(_alerte("d1", prise_action_date=None), snap_id="d1"),
    ])
    monkeypatch.setattr(dossier_model, "db", stub)
    assert len(dossier_model.list_prescription_alerts(NOW + timedelta(days=60))) == 1


def test_la_fenetre_pleine_se_mesure_avant_le_filtrage(monkeypatch, caplog):
    """Measure full-window truncation before Python-side filtering."""
    lot = [
        _FakeSnap(_alerte(f"d{i}", prise_action_date=NOW), snap_id=f"d{i}")
        for i in range(50)
    ]
    monkeypatch.setattr(dossier_model, "db", _ChainQueryStub(stream_result=lot))
    with caplog.at_level("WARNING"):
        alertes = dossier_model.list_prescription_alerts(NOW + timedelta(days=60))
    assert alertes == []
    assert any("result window full" in r.message for r in caplog.records)



def _year() -> int:
    return datetime.now(timezone.utc).year


def test_suggest_file_number_increments_top_result(monkeypatch):
    stub = _ChainQueryStub(
        stream_result=[_FakeSnap({"file_number": f"{_year()}-007"}, snap_id="d1")]
    )
    monkeypatch.setattr(dossier_model, "db", stub)
    assert dossier_model._suggest_next_file_number() == f"{_year()}-008"


def test_suggest_file_number_empty_year_starts_at_one(monkeypatch):
    monkeypatch.setattr(dossier_model, "db", _ChainQueryStub(stream_result=[]))
    assert dossier_model._suggest_next_file_number() == f"{_year()}-001"


def test_suggest_file_number_unparseable_falls_back(monkeypatch):
    stub = _ChainQueryStub(
        stream_result=[_FakeSnap({"file_number": f"{_year()}-XYZ"}, snap_id="d1")]
    )
    monkeypatch.setattr(dossier_model, "db", stub)
    assert dossier_model._suggest_next_file_number() == f"{_year()}-001"



def _urgent_step_fixture() -> _FakeProtocolDb:
    cutoff_safe = NOW + timedelta(days=3)
    steps = [
        _step_snap({"id": "s1", "title": "Étape 1", "status": "en_retard",
                    "deadline_date": cutoff_safe - timedelta(days=10)}, "p1"),
        _step_snap({"id": "s2", "title": "Étape 2", "status": "à_venir",
                    "deadline_date": cutoff_safe}, "p1"),
        _step_snap({"id": "s3", "title": "Étape 3", "status": "à_venir",
                    "deadline_date": cutoff_safe}, "p2"),
        _step_snap({"id": "s4", "title": "Étape 4", "status": "complété",
                    "deadline_date": cutoff_safe}, "p1"),
        _step_snap({"id": "s5", "title": "Étape 5", "status": "à_venir",
                    "deadline_date": cutoff_safe}, "p9"),
    ]
    protocols = {
        "p1": {"id": "p1", "title": "Protocole 1", "status": "actif",
               "dossier_file_number": "2026-001"},
        "p2": {"id": "p2", "title": "Protocole 2", "status": "complété",
               "dossier_file_number": "2026-002"},
        "p9": None,
    }
    return _FakeProtocolDb(steps, protocols)


def test_list_urgent_steps_joins_and_filters_parents(monkeypatch):
    fake_db = _urgent_step_fixture()
    monkeypatch.setattr(protocol_model, "db", fake_db)
    steps = protocol_model.list_urgent_steps(NOW + timedelta(days=14))

    assert [s["id"] for s in steps] == ["s1", "s2"]
    for step in steps:
        assert step["_protocol_id"] == "p1"
        assert step["_protocol_title"] == "Protocole 1"
        assert step["_dossier_file_number"] == "2026-001"


def test_list_urgent_steps_dedupes_parent_fetches(monkeypatch):
    fake_db = _urgent_step_fixture()
    monkeypatch.setattr(protocol_model, "db", fake_db)
    protocol_model.list_urgent_steps(NOW + timedelta(days=14))

    assert len(fake_db.get_all_calls) == 1
    fetched = fake_db.get_all_calls[0]
    assert sorted(fetched) == ["p1", "p2", "p9"]
    assert len(fetched) == len(set(fetched))


def test_list_urgent_steps_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(protocol_model, "db", _ExplodingDb())
    assert protocol_model.list_urgent_steps(NOW) == []



def test_quick_stats_shape_and_passthrough(monkeypatch):
    monkeypatch.setattr(
        invoice_model, "get_dashboard_invoice_pulse_strict",
        lambda _today=None: {
            "billed": {"month": 120000, "quarter": 350000},
            "outstanding": {"envoyée": 200000, "en_retard": 50075},
        },
    )
    monkeypatch.setattr(
        time_entry_model, "get_unbilled_totals_strict",
        lambda: {"hours": 12.3, "amount": 45678},
    )
    monkeypatch.setattr(
        expense_model, "get_unbilled_totals_strict",
        lambda: {"amount": 8000},
    )
    monkeypatch.setattr(
        admin_ledger_model, "get_firm_admin_snapshot",
        lambda: {
            "accounts": [
                {"account_type": "opérations", "ledger_balance": 900000, "reconciliation_overdue": False},
                {"account_type": "carte_crédit", "ledger_balance": 12345, "reconciliation_overdue": True},
            ],
        },
    )
    monkeypatch.setattr(
        trust_model, "get_firm_trust_snapshot",
        lambda: {"total_held_cents": 333, "reconciliation_overdue": True},
    )

    stats = dashboard._get_quick_stats(today=date(2026, 6, 11))
    assert stats == {
        "billed_month": 120000,
        "billed_quarter": 350000,
        "billed_unavailable": False,
        "unbilled_hours": 12.3,
        "unbilled_time_amount": 45678,
        "unbilled_expenses": 8000,
        "unbilled_amount": 53678,
        "unbilled_unavailable": False,
        "outstanding_invoices": 250075,
        "outstanding_unavailable": False,
        "outstanding_links": [
            {"status": "envoyée", "label": "Envoyées", "amount": 200000},
            {"status": "en_retard", "label": "En retard", "amount": 50075},
        ],
        "admin_ops_total": 900000,
        "admin_reconciliation_overdue": False,
        "admin_unavailable": False,
        "trust_total": 333,
        "trust_reconciliation_overdue": True,
        "trust_unavailable": False,
    }


def test_quick_stats_degrades_per_stat(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("aggregation failed")

    monkeypatch.setattr(
        invoice_model, "get_dashboard_invoice_pulse_strict",
        lambda _today=None: {
            "billed": {"month": 500, "quarter": 1500},
            "outstanding": {"envoyée": 150, "en_retard": 50},
        },
    )
    monkeypatch.setattr(
        time_entry_model, "get_unbilled_totals_strict",
        lambda: {"hours": 1.5, "amount": 100},
    )
    monkeypatch.setattr(expense_model, "get_unbilled_totals_strict", _boom)
    monkeypatch.setattr(
        admin_ledger_model, "get_firm_admin_snapshot", _boom,
    )
    monkeypatch.setattr(
        trust_model, "get_firm_trust_snapshot",
        lambda: {"total_held_cents": 777, "reconciliation_overdue": False},
    )

    stats = dashboard._get_quick_stats(today=date(2026, 6, 11))
    assert stats["unbilled_unavailable"] is True
    assert stats["admin_unavailable"] is True
    assert stats["billed_unavailable"] is False
    assert stats["billed_month"] == 500
    assert stats["outstanding_invoices"] == 200
    assert [link["amount"] for link in stats["outstanding_links"]] == [150, 50]
    assert stats["trust_unavailable"] is False
    assert stats["trust_total"] == 777


def test_quick_stats_keep_the_invoice_links_when_the_sums_fail(monkeypatch):
    """Unavailable sums keep invoice links visible and display unavailable instead of 0."""
    def _boom(*_a, **_k) -> dict:
        raise RuntimeError("sums failed")

    monkeypatch.setattr(invoice_model, "get_dashboard_invoice_pulse_strict", _boom)
    monkeypatch.setattr(
        time_entry_model, "get_unbilled_totals_strict",
        lambda: {"hours": 0.0, "amount": 0},
    )
    monkeypatch.setattr(
        expense_model, "get_unbilled_totals_strict",
        lambda: {"amount": 0},
    )
    monkeypatch.setattr(
        admin_ledger_model, "get_firm_admin_snapshot",
        lambda: {"accounts": []},
    )
    monkeypatch.setattr(
        trust_model, "get_firm_trust_snapshot",
        lambda: {"total_held_cents": 0, "reconciliation_overdue": False},
    )

    stats = dashboard._get_quick_stats(today=date(2026, 6, 11))
    assert stats["billed_unavailable"] is True
    assert stats["outstanding_unavailable"] is True
    assert stats["outstanding_invoices"] == 0
    assert stats["outstanding_links"] == [
        {"status": "envoyée", "label": "Envoyées", "amount": 0},
        {"status": "en_retard", "label": "En retard", "amount": 0},
    ]


def test_the_strict_totals_raise_and_their_fail_open_twin_answers_zero(monkeypatch,
                                                                        caplog):
    def _boom(*_a, **_k):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(invoice_model, "list_invoices_strict", _boom)
    with pytest.raises(RuntimeError):
        invoice_model.get_outstanding_totals_strict()
    with caplog.at_level("WARNING", logger=invoice_model.logger.name):
        assert invoice_model.get_outstanding_totals() == {"envoyée": 0, "en_retard": 0}
    assert [r.getMessage() for r in caplog.records if r.name == invoice_model.logger.name] == [
        "get_outstanding_totals: failed: RuntimeError"]



def test_urgent_tasks_cutoff_overdue_flags_and_sort(monkeypatch):
    captured: dict = {}

    overdue_old = {"id": "o1", "due_date": NOW - timedelta(days=5)}
    overdue_new = {"id": "o2", "due_date": NOW - timedelta(days=1)}
    future_near = {"id": "f1", "due_date": NOW + timedelta(days=1)}
    future_far = {"id": "f2", "due_date": NOW + timedelta(days=3)}

    def fake_list_urgent_tasks(cutoff: datetime, limit: int = 50) -> list[dict]:
        captured["cutoff"] = cutoff
        return [future_far, overdue_new, future_near, overdue_old]

    monkeypatch.setattr(task_model, "list_urgent_tasks", fake_list_urgent_tasks)

    result = dashboard._get_urgent_tasks(NOW)
    assert captured["cutoff"] == NOW + timedelta(days=14)
    assert [t["id"] for t in result] == ["o1", "o2", "f1", "f2"]
    assert [t["_overdue"] for t in result] == [True, True, False, False]


def test_urgent_tasks_model_failure_returns_empty(monkeypatch):
    def _boom(cutoff: datetime, limit: int = 50) -> list[dict]:
        raise RuntimeError("query failed")

    monkeypatch.setattr(task_model, "list_urgent_tasks", _boom)
    assert dashboard._get_urgent_tasks(NOW) == []



def test_urgent_protocol_steps_overdue_first_sort(monkeypatch):
    captured: dict = {}

    s_overdue = {"id": "s1", "deadline_date": NOW - timedelta(days=2),
                 "_protocol_id": "p1"}
    s_today = {"id": "s2", "deadline_date": NOW + timedelta(hours=4),
               "_protocol_id": "p1"}
    s_later = {"id": "s3", "deadline_date": NOW + timedelta(days=10),
               "_protocol_id": "p1"}

    def fake_list_urgent_steps(cutoff: datetime, limit: int = 50) -> list[dict]:
        captured["cutoff"] = cutoff
        return [s_later, s_overdue, s_today]

    monkeypatch.setattr(protocol_model, "list_urgent_steps", fake_list_urgent_steps)

    result = dashboard._get_urgent_protocol_steps(NOW)
    assert captured["cutoff"] == NOW + timedelta(days=14)
    assert [s["id"] for s in result] == ["s1", "s2", "s3"]
    assert [s["_overdue"] for s in result] == [True, False, False]



def test_prescription_alerts_cutoff_clamp_and_juridical_dates(monkeypatch):
    captured: dict = {}

    saturday = datetime(2026, 6, 20, 0, 0, tzinfo=UTC)
    wednesday = datetime(2026, 6, 17, 0, 0, tzinfo=UTC)
    past = NOW - timedelta(days=2)

    d_sat = {"id": "d1", "prescription_date": saturday}
    d_wed = {"id": "d2", "prescription_date": wednesday}
    d_past = {"id": "d3", "prescription_date": past}

    def fake_list_prescription_alerts(cutoff: datetime, limit: int = 50) -> list[dict]:
        captured["cutoff"] = cutoff
        return [d_sat, d_wed, d_past]

    monkeypatch.setattr(
        dossier_model, "list_prescription_alerts", fake_list_prescription_alerts
    )

    alerts = dashboard._get_prescription_alerts(NOW)
    assert captured["cutoff"] == NOW + timedelta(days=60)
    assert [a["id"] for a in alerts] == ["d3", "d2", "d1"]

    by_id = {a["id"]: a for a in alerts}
    assert by_id["d3"]["_days_remaining"] == 0
    assert by_id["d2"]["_last_action_date"] == date(2026, 6, 17)
    assert by_id["d2"]["_last_action_differs"] is False
    assert by_id["d1"]["_last_action_date"] == date(2026, 6, 19)
    assert by_id["d1"]["_last_action_differs"] is True


def test_prescription_alert_on_26_december_uses_both_calendars(monkeypatch):
    """Countdown follows civil calendar (art. 2879 C.c.Q.); filing deadline follows procedural calendar (art. 82 C.p.c.)."""
    now = datetime(2025, 12, 22, 17, 0, tzinfo=UTC)
    d = {"id": "d1", "prescription_date": datetime(2025, 12, 26, tzinfo=UTC)}
    monkeypatch.setattr(
        dossier_model, "list_prescription_alerts",
        lambda cutoff, limit=50: [d],
    )
    [alert] = dashboard._get_prescription_alerts(now)
    assert alert["_days_remaining"] == 4
    assert alert["_last_action_date"] == date(2025, 12, 24)
    assert alert["_last_action_differs"] is True


def test_last_action_label_names_the_filing_day_not_a_jour_ouvrable():
    """Label must match the procedural filing deadline rather than a civil jour ouvrable."""
    import pathlib
    src = (pathlib.Path(dashboard.__file__).resolve().parent.parent
           / "templates" / "dashboard" / "index.html").read_text(
               encoding="utf-8")
    assert "Dernier jour pour déposer la demande" in src
    assert "Dernier jour ouvrable" not in src



def test_hearings_in_range_excludes_cancelled(monkeypatch):
    h_ok = {"id": "h1", "status": "confirmée"}
    h_cancelled = {"id": "h2", "status": "annulée"}

    monkeypatch.setattr(
        hearing_model, "list_hearings_in_range",
        lambda date_from, date_to, limit=100: [h_ok, h_cancelled],
    )

    result = dashboard._get_hearings_in_range(NOW, NOW + timedelta(days=7))
    assert [h["id"] for h in result] == ["h1"]
