"""Fail-safe handling of corrupt stored invoice amounts across model, web, connector, and logs without leaking values."""

import html
import itertools
import logging
import os
import pathlib
import re
import sys
import traceback
from datetime import date, datetime, timezone
from unittest import mock

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import admin_ledger, expense, time_entry, trust
    _PRELOADED_MODELS = (admin_ledger, expense, time_entry, trust)
    from models import invoice as invoice_model
    import mcp.bearer as bearer
    import mcp.handlers as handlers
    import mcp.store as store
    import mcp.tools as tools
    import routes.admin_ledger as admin_ledger_routes
    import routes.dossiers as dossiers_routes
    import routes.invoices as invoices_routes
    import routes.parties as parties_routes

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402
from tests._frozen_clock import freeze_deadlines  # noqa: E402
from tests.mcp.test_mcp_jsonrpc import _make_app, _rpc, _token_doc  # noqa: E402
from tests.mcp.test_mcp_output_schemas import _conforms  # noqa: E402
from tz import to_mtl  # noqa: E402
from utils.format_fr import format_cents_fr  # noqa: E402
from utils.icons import ms  # noqa: E402

UTC = timezone.utc
INV = "inv-illisible-1"
NUMBER = "2031-F041"
ETAG = "aaaaaaaa-1111-4222-8333-444444444444"
NOON = datetime(2031, 3, 11, 12, tzinfo=UTC)
TODAY = date(2031, 3, 11)
# Use ASCII spaces in corrupt fixtures so NBSP-formatted UI text cannot match by accident.
TEXT = "150,00 $"
OTHER_TEXT = "1 234,56 $"
_SEARCHED = (TEXT, OTHER_TEXT)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _invoice(status: str = "envoyée", **over) -> dict:
    doc = {
        "id": INV, "invoice_number": NUMBER, "status": status,
        "dossier_id": "dos-41", "dossier_file_number": "2031-041",
        "dossier_title": "Exemple c. Témoin", "client_id": "cli-41",
        "client_name": "Cliente Exemple",
        "date": datetime(2031, 2, 3, tzinfo=UTC),
        "due_date": _midnight(date(2031, 3, 3)),
        "subtotal_fees": 64000, "subtotal_expenses": 0, "subtotal": 64000,
        "gst_rate": 500, "gst_amount": 3200,
        "qst_rate": 9975, "qst_amount": 6384, "total": 73584,
        "retainer_applied": 0, "amount_due": 73584, "amount_paid": 0,
        "paid_date": None, "etag": ETAG,
    }
    doc.update(over)
    return doc


def _fake_modules() -> list:
    discovered = [m for n, m in sorted(sys.modules.items())
                  if (n.startswith("models.") or n in ("dav.sync",
                                                       "mcp.write_support"))
                  and getattr(m, "db", None) is not None]
    return list(dict.fromkeys([*_PRELOADED_MODELS, *discovered]))


@pytest.fixture
def fake(monkeypatch):
    world = install(monkeypatch, *_fake_modules())
    freeze_deadlines(monkeypatch, NOON)
    return world


def _seed(fake, doc: dict) -> dict:
    iid = doc["id"]
    fake.seed(f"invoices/{iid}", doc)
    fake.seed(f"invoices/{iid}/lineitems/li-{iid}", {
        "id": f"li-{iid}", "type": "fee", "source_id": f"te-{iid}",
        "date": datetime(2031, 1, 20, tzinfo=UTC), "description": "Rédaction",
        "hours": 2.0, "rate": 32000, "amount": 64000, "taxable": True})
    fake.seed(f"timeentries/te-{iid}", {
        "id": f"te-{iid}", "dossier_id": doc.get("dossier_id", ""),
        "date": datetime(2031, 1, 20, tzinfo=UTC), "hours": 2.0,
        "rate": 32000, "amount": 64000, "billable": True, "invoiced": True,
        "invoice_id": iid, "etag": f"te-{iid}-e0"})
    fake.reset_logs()
    return fake.peek(f"invoices/{iid}")


def _with(doc: dict, field: str, value) -> dict:
    out = dict(doc)
    if value is _ABSENT:
        out.pop(field, None)
    else:
        out[field] = value
    return out


_ABSENT = object()

# Includes NaN and infinite floats that Firestore can store and int() rejects.
_STORED_AMOUNTS = [0, 57312, -1, "57312", " 12 ", 573.12, True, None, "",
                   "1 234,56", "573.12", TEXT, float("inf"), float("nan"),
                   b"12", b"x", [], {}, datetime(2031, 3, 3, tzinfo=UTC)]


def _carries(record: logging.LogRecord, needle: str) -> bool:
    """Whether *needle* is anywhere in *record*: its message, arguments,
    structured fields, exception text, or its traceback rendered with every
    chained exception."""
    parts = [logging.Formatter().format(record), record.getMessage(),
             repr(record.args), repr(getattr(record, "json_fields", None)),
             record.exc_text or ""]
    if record.exc_info and record.exc_info[1] is not None:
        parts.append("".join(traceback.format_exception(*record.exc_info)))
    return any(needle in part for part in parts)


def _assert_no_record_carries(caplog, *needles: str) -> None:
    for record in caplog.records:
        for needle in needles:
            assert not _carries(record, needle), (
                needle, record.name, record.getMessage())


def _pallas_invoice_lines(caplog) -> list[dict]:
    return [r.json_fields for r in caplog.records if r.name == "pallas.invoice"]



def test_every_balance_field_has_its_french_name():
    """Refusals name balance fields in French without quoting stored values."""
    assert set(invoice_model.BALANCE_FIELD_LABELS) == set(
        invoice_model._BALANCE_FIELDS)
    assert invoice_model.BALANCE_FIELD_LABELS == {
        "amount_due": "montant dû", "amount_paid": "montant payé",
        "write_offs": "radiations", "interest_charges": "avis d'intérêts"}


def test_the_sentence_names_the_invoice_and_the_field_never_the_value():
    assert invoice_model.unreadable_amount_message(
        "amount_paid", "son solde et son statut ne peuvent pas être jugés") == (
        "Le montant payé enregistré sur cette facture est illisible : son "
        "solde et son statut ne peuvent pas être jugés. La facture doit "
        "d'abord être réparée.")
    assert invoice_model.unreadable_amount_message(
        "amount_due", "x", number=NUMBER) == (
        "Le montant dû enregistré sur la facture 2031-F041 est illisible : x. "
        "La facture doit d'abord être réparée.")

_SEND_REFUSAL = (
    "une fois envoyée, son solde ne pourrait jamais être jugé, et rien n'a "
    "été écrit")


@pytest.mark.parametrize("field,value", [
    ("amount_due", TEXT), ("amount_due", None), ("amount_due", ""),
    ("amount_due", float("nan")), ("amount_paid", None), ("amount_paid", ""),
], ids=["due-text", "due-none", "due-empty", "due-nan", "paid-none",
        "paid-empty"])
def test_a_brouillon_whose_balance_cannot_be_read_is_never_sent(
        fake, caplog, field, value):
    """Drafts with unreadable balance amounts cannot be sent because issued invoices require computable lateness."""
    before = _seed(fake, _invoice(status="brouillon", **{field: value}))
    with caplog.at_level(logging.DEBUG):
        written, errors = invoice_model.update_status_report(
            INV, "envoyée", expected_etag=ETAG)
    assert written is None
    assert errors == [invoice_model.unreadable_amount_message(
        field, _SEND_REFUSAL)]
    assert fake.peek(f"invoices/{INV}") == before and fake.commits == []
    (line,) = _pallas_invoice_lines(caplog)
    assert (line["event"], line["operation"], line["reason"]) == (
        "invoice_refused", "status", "montant_illisible")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_the_send_s_refusal_in_full():
    assert invoice_model.unreadable_amount_message("amount_due", _SEND_REFUSAL) == (
        "Le montant dû enregistré sur cette facture est illisible : une fois "
        "envoyée, son solde ne pourrait jamais être jugé, et rien n'a été "
        "écrit. La facture doit d'abord être réparée.")


def test_the_send_is_judged_exactly_on_the_balance_s_authority(fake):
    values = [_ABSENT, *_STORED_AMOUNTS]
    for due, paid in itertools.product(values, repeat=2):
        doc = _with(_with(_invoice(status="brouillon"), "amount_due", due),
                    "amount_paid", paid)
        _seed(fake, doc)
        _written, errors = invoice_model.update_status_report(
            INV, "envoyée", expected_etag=ETAG)
        moves = invoice_model.unreadable_transition_field(doc)
        balance = invoice_model.unreadable_balance_field(doc)
        if moves is not None:
            assert errors == [invoice_model.unreadable_amount_message(
                moves, "son changement de statut ne peut pas être jugé, et "
                "rien n'a été écrit")], doc
        elif balance is not None:
            assert errors == [invoice_model.unreadable_amount_message(
                balance, _SEND_REFUSAL)], doc
        else:
            assert errors == [], doc
            assert fake.peek(f"invoices/{INV}")["status"] == "envoyée", doc

_VOID_REFUSAL = "son annulation ne peut pas être jugée, et rien n'a été annulé"


@pytest.mark.parametrize("status,field,value", [
    ("envoyée", "amount_due", TEXT),
    ("envoyée", "amount_paid", TEXT),
    ("en_retard", "amount_paid", None),
    ("envoyée", "amount_paid", ""),
    ("brouillon", "amount_paid", OTHER_TEXT),
    ("brouillon", "amount_paid", float("inf")),
], ids=["sent-due-text", "sent-paid-text", "late-paid-none",
        "sent-paid-empty", "draft-paid-text", "draft-paid-infinite"])
def test_the_void_refuses_by_name_what_its_authority_cannot_read(
        fake, caplog, status, field, value):
    """``void_invoice_report`` validates ``amount_paid`` through transition authority before writing."""
    before = _seed(fake, _invoice(status=status, **{field: value}))
    source = fake.peek(f"timeentries/te-{INV}")
    with caplog.at_level(logging.DEBUG):
        report, errors = invoice_model.void_invoice_report(
            INV, expected_etag=ETAG, reason="Émise par erreur.")
    assert report is None
    assert errors == [invoice_model.unreadable_amount_message(
        field, _VOID_REFUSAL)]
    assert fake.peek(f"invoices/{INV}") == before
    assert fake.peek(f"timeentries/te-{INV}") == source
    assert fake.commits == []
    (line,) = _pallas_invoice_lines(caplog)
    assert (line["event"], line["operation"], line["reason"]) == (
        "invoice_refused", "void", "montant_illisible")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_the_void_s_refusal_in_full():
    assert invoice_model.unreadable_amount_message("amount_paid", _VOID_REFUSAL) == (
        "Le montant payé enregistré sur cette facture est illisible : son "
        "annulation ne peut pas être jugée, et rien n'a été annulé. La "
        "facture doit d'abord être réparée.")


@pytest.mark.parametrize("paid,shown", [(12345, "123,45"), ("12345", "123,45")],
                         ids=["cents", "digits"])
def test_a_recorded_payment_still_refuses_the_void_naming_its_amount(
        fake, paid, shown):
    _seed(fake, _invoice(status="envoyée", amount_paid=paid))
    report, errors = invoice_model.void_invoice_report(INV, expected_etag=ETAG)
    assert report is None
    (error,) = errors
    assert error.startswith(
        f"Cette facture porte un encaissement de {format_cents_fr(12345)} : "
        "contre-passez l'écriture dans « Administration »")
    assert shown in error
    assert fake.commits == []


def test_the_void_is_judged_exactly_on_the_transitions_authority(fake):
    values = [_ABSENT, *_STORED_AMOUNTS]
    for status in ("brouillon", "envoyée", "en_retard"):
        for due, paid in itertools.product(values, repeat=2):
            doc = _with(_with(_invoice(status=status), "amount_due", due),
                        "amount_paid", paid)
            _seed(fake, doc)
            report, errors = invoice_model.void_invoice_report(
                INV, expected_etag=ETAG)
            field = invoice_model.unreadable_transition_field(doc)
            if field is not None:
                assert errors == [invoice_model.unreadable_amount_message(
                    field, _VOID_REFUSAL)], (status, doc)
            elif invoice_model._payment_recorded(doc):
                assert len(errors) == 1 and errors[0].startswith(
                    "Cette facture porte un encaissement de "), (status, doc)
            else:
                assert errors == [], (status, doc)
                assert fake.peek(f"invoices/{INV}")["status"] == "annulée"
                assert report["released_time_entry_ids"] == [f"te-{INV}"]



@pytest.fixture
def client(fake):
    app = Flask(__name__, template_folder=str(_ATHENA / "templates"),
                static_folder=str(_ATHENA / "static"))
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms, csp_nonce="n")
    app.jinja_env.filters.update(
        to_mtl=to_mtl,
        cents_fr=lambda c: format_cents_fr(c) if c is not None else "",
        jsattr=lambda v: v,
    )
    for bp in (invoices_routes.invoices_bp, admin_ledger_routes.admin_bp,
               dossiers_routes.dossiers_bp, parties_routes.parties_bp):
        app.register_blueprint(bp)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = "u1"
        s["user_email"] = "test@example.com"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return c


def _flat(page: str) -> str:
    """The page's text: tags dropped, entities read, every run of
    whitespace — the formatter's no-break spaces included — one space."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _row(page: str, number: str) -> str:
    start = page.index(number)
    return page[start:page.index("</a>", start)]


_SHEET_NOTICE = "son solde et son statut ne peuvent pas être jugés"


@pytest.mark.parametrize("status,field,value,issued", [
    ("envoyée", "amount_paid", TEXT, True),
    ("en_retard", "amount_due", None, True),
    ("brouillon", "amount_due", "", False),
    ("payée", "amount_paid", None, False),
    ("annulée", "amount_paid", OTHER_TEXT, False),
], ids=["sent-paid-text", "late-due-none", "draft-due-empty",
        "paid-paid-none", "void-paid-text"])
def test_the_sheet_says_illisible_and_offers_no_status_nor_payment(
        fake, client, caplog, status, field, value, issued):
    _seed(fake, _invoice(status=status, **{field: value}))
    with caplog.at_level(logging.DEBUG):
        response = client.get(f"/factures/{INV}")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    text = _flat(page)
    assert invoice_model.unreadable_amount_message(field, _SHEET_NOTICE) in text
    assert "Solde illisible" in text
    assert ("Retard illisible" in text) is issued
    assert f"/factures/{INV}/status" not in page
    assert f"/factures/{INV}/void" not in page
    assert "Un encaissement se saisit dans" not in text
    assert ("Modifier le brouillon" in text) is (status == "brouillon")
    assert (f"/factures/{INV}/delete" in page) is (status == "annulée")
    for needle in _SEARCHED:
        assert needle not in page
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_the_sheet_s_notice_in_full(fake, client):
    _seed(fake, _invoice(amount_paid=TEXT))
    text = _flat(client.get(f"/factures/{INV}").get_data(as_text=True))
    assert ("Le montant payé enregistré sur cette facture est illisible : son "
            "solde et son statut ne peuvent pas être jugés. La facture doit "
            "d'abord être réparée.") in text


def test_one_unreadable_amount_never_hides_the_other_s_figure(fake, client):
    """Sheet reads ``amount_due`` and ``amount_paid`` independently so one unreadable value does not hide the other."""
    _seed(fake, _invoice(retainer_applied=20000, amount_due=53584,
                         amount_paid=TEXT))
    text = _flat(client.get(f"/factures/{INV}").get_data(as_text=True))
    assert "Montant dû à l'émission 535,84 $" in text
    assert "Encaissé illisible" in text
    _seed(fake, _invoice(retainer_applied=20000, amount_due="",
                         amount_paid=OTHER_TEXT))
    response = client.get(f"/factures/{INV}")
    assert response.status_code == 200
    text = _flat(response.get_data(as_text=True))
    assert "Montant dû à l'émission illisible" in text
    assert "Encaissé illisible" in text
    assert invoice_model.unreadable_amount_message(
        "amount_due", _SHEET_NOTICE) in text
    _seed(fake, _invoice(amount_due=None))
    text = _flat(client.get(f"/factures/{INV}").get_data(as_text=True))
    assert "Montant dû à l'émission illisible" in text


@pytest.mark.parametrize("status", invoice_model.VALID_STATUSES)
def test_the_sheet_never_fails_on_a_stored_amount(fake, client, status):
    for field in ("amount_due", "amount_paid"):
        for value in (57312, TEXT, None, "", float("inf"), float("nan"),
                      [57312], b"x"):
            doc = _invoice(status=status, **{field: value})
            _seed(fake, doc)
            response = client.get(f"/factures/{INV}")
            assert response.status_code == 200, (status, field, value)
            text = _flat(response.get_data(as_text=True))
            unreadable = invoice_model.unreadable_balance_field(doc)
            assert ("Solde illisible" in text) is (unreadable is not None), (
                status, field, value)


def test_a_normal_invoice_s_sheet_is_unchanged(fake, client):
    _seed(fake, _invoice())
    page = client.get(f"/factures/{INV}").get_data(as_text=True)
    text = _flat(page)
    assert "Solde 735,84 $" in text
    assert "Retard 8 jours (depuis le 2031-03-04)" in text
    assert "Marquer en retard" in text and f"/factures/{INV}/void" in page
    assert "Un encaissement se saisit dans" in text
    assert "illisible" not in text


def test_the_list_row_says_illisible_without_echue(fake, client, caplog):
    _seed(fake, _invoice(id="inv-a", invoice_number="2031-F051",
                         amount_paid=TEXT,
                         date=datetime(2031, 1, 21, tzinfo=UTC)))
    _seed(fake, _invoice(id="inv-b", invoice_number="2031-F052",
                         date=datetime(2031, 1, 22, tzinfo=UTC)))
    _seed(fake, _invoice(id="inv-c", invoice_number="2031-F053",
                         status="annulée", amount_due=None,
                         date=datetime(2031, 1, 23, tzinfo=UTC)))
    with caplog.at_level(logging.DEBUG):
        response = client.get("/factures/")
        fragment = client.get("/factures/", headers={"HX-Request": "true"})
    for page in (response.get_data(as_text=True),
                 fragment.get_data(as_text=True)):
        unreadable = _flat(_row(page, "2031-F051"))
        assert "illisible" in unreadable and "Échue" not in unreadable
        assert "sur 735,84 $" in unreadable
        assert "Échue · 8 j" in _flat(_row(page, "2031-F052"))
        voided = _flat(_row(page, "2031-F053"))
        assert "illisible" not in voided and "735,84 $" in voided
        for needle in _SEARCHED:
            assert needle not in page
    assert response.status_code == fragment.status_code == 200
    _assert_no_record_carries(caplog, *_SEARCHED)

_READ_REFUSAL = (
    "son solde et son retard ne peuvent pas être lus, et rien n'est rendu")
_WRITE_REFUSAL = "son solde ne peut pas être lu, et rien n'a été écrit"


def test_the_connector_s_refusals_in_full():
    assert handlers._UNREADABLE_READ == _READ_REFUSAL
    assert handlers._UNREADABLE_WRITE == _WRITE_REFUSAL
    assert invoice_model.unreadable_amount_message(
        "amount_paid", _READ_REFUSAL, number=NUMBER) == (
        "Le montant payé enregistré sur la facture 2031-F041 est illisible : "
        "son solde et son retard ne peuvent pas être lus, et rien n'est "
        "rendu. La facture doit d'abord être réparée.")
    assert invoice_model.unreadable_amount_message(
        "amount_due", _WRITE_REFUSAL, number=NUMBER) == (
        "Le montant dû enregistré sur la facture 2031-F041 est illisible : "
        "son solde ne peut pas être lu, et rien n'a été écrit. La facture "
        "doit d'abord être réparée.")


@pytest.mark.parametrize("status", invoice_model.VALID_STATUSES)
def test_get_invoice_refuses_by_name_or_answers_never_fails(fake, status):
    for field in ("amount_due", "amount_paid"):
        for value in (57312, TEXT, None, "", float("inf"), [57312], b"x"):
            doc = _invoice(status=status, **{field: value})
            _seed(fake, doc)
            unreadable = invoice_model.unreadable_balance_field(doc)
            if unreadable is None:
                payload = handlers.get_invoice({"invoice_id": INV})
                assert payload["found"] is True
                _conforms("get_invoice", payload)
                continue
            with pytest.raises(tools.ToolArgumentError) as refused:
                handlers.get_invoice({"invoice_id": INV})
            assert str(refused.value) == invoice_model.unreadable_amount_message(
                unreadable, _READ_REFUSAL, number=NUMBER), (field, value)
            assert refused.value.reason == "invoice_refused"
            assert fake.commits == []


@pytest.mark.parametrize("args", [{}, {"dossier_id": "dos-41"},
                                  {"status_group": "impayée"}],
                         ids=["register", "dossier", "unpaid"])
def test_list_invoices_refuses_by_name(fake, args):
    _seed(fake, _invoice(id="inv-ok", invoice_number="2031-F040"))
    _seed(fake, _invoice(amount_paid=TEXT))
    with pytest.raises(tools.ToolArgumentError) as refused:
        handlers.list_invoices(dict(args))
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        "amount_paid", _READ_REFUSAL, number=NUMBER)
    assert TEXT not in str(refused.value)


def test_get_billing_snapshot_refuses_by_name_before_its_total(fake):
    """``get_billing_snapshot`` fails closed by field name rather than omitting unreadable invoices from totals."""
    _seed(fake, _invoice(id="inv-ok", invoice_number="2031-F040"))
    _seed(fake, _invoice(status="en_retard", amount_due=None))
    with pytest.raises(tools.ToolArgumentError) as refused:
        handlers.get_billing_snapshot({})
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        "amount_due", _READ_REFUSAL, number=NUMBER)


def test_a_readable_register_is_unchanged(fake):
    _seed(fake, _invoice(id="inv-ok", invoice_number="2031-F040",
                         date=datetime(2031, 2, 4, tzinfo=UTC)))
    _seed(fake, _invoice())
    payload = handlers.list_invoices({})
    assert [r["invoice_number"] for r in payload["items"]] == [
        "2031-F040", NUMBER]
    _conforms("list_invoices", payload)
    snapshot = handlers.get_billing_snapshot({})
    assert snapshot["outstanding_cents"] == 2 * 73584


def _void_args(**over) -> dict:
    return {"invoice_id": INV, "status": "annulée",
            "void_reason": "Émise par erreur.", "expected_etag": ETAG, **over}


@pytest.mark.parametrize("status,field,value", [
    ("brouillon", "amount_due", TEXT),
    ("brouillon", "amount_paid", ""),
    ("envoyée", "amount_paid", None),
    ("en_retard", "amount_due", OTHER_TEXT),
], ids=["draft-due-text", "draft-paid-empty", "sent-paid-none",
        "late-due-text"])
def test_the_connector_s_void_refuses_before_any_commit(
        fake, caplog, status, field, value):
    before = _seed(fake, _invoice(status=status, **{field: value}))
    source = fake.peek(f"timeentries/te-{INV}")
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.ToolArgumentError) as refused:
        handlers.update_invoice(_void_args())
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        field, _WRITE_REFUSAL, number=NUMBER)
    assert refused.value.reason == "invoice_refused"
    assert fake.peek(f"invoices/{INV}") == before
    assert fake.peek(f"timeentries/te-{INV}") == source
    assert fake.commits == []
    _assert_no_record_carries(caplog, *_SEARCHED)


@pytest.mark.parametrize("field,value", [
    ("amount_due", TEXT), ("amount_paid", None), ("amount_paid", ""),
], ids=["due-text", "paid-none", "paid-empty"])
def test_the_connector_s_send_reaches_the_model_s_refusal(
        fake, caplog, field, value):
    before = _seed(fake, _invoice(status="brouillon", **{field: value}))
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.ToolArgumentError) as refused:
        handlers.update_invoice({"invoice_id": INV, "status": "envoyée",
                                 "expected_etag": ETAG})
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        field, _SEND_REFUSAL)
    assert refused.value.reason == "invoice_refused"
    assert fake.peek(f"invoices/{INV}") == before and fake.commits == []
    (line,) = _pallas_invoice_lines(caplog)
    assert line["reason"] == "montant_illisible"
    _assert_no_record_carries(caplog, *_SEARCHED)


@pytest.mark.parametrize("status,args", [
    ("envoyée", {"status": "envoyée"}),
    ("en_retard", {"status": "en_retard"}),
    ("annulée", {"status": "annulée", "void_reason": "Émise par erreur."}),
], ids=["sent-again", "late-again", "void-again"])
def test_a_same_status_call_refuses_by_name(fake, caplog, status, args):
    before = _seed(fake, _invoice(status=status, amount_paid=TEXT))
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.ToolArgumentError) as refused:
        handlers.update_invoice({"invoice_id": INV, "expected_etag": ETAG,
                                 **args})
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        "amount_paid", _WRITE_REFUSAL, number=NUMBER)
    assert fake.peek(f"invoices/{INV}") == before and fake.commits == []
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_a_draft_correction_refuses_by_name(fake, caplog):
    before = _seed(fake, _invoice(status="brouillon", amount_due=TEXT))
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.ToolArgumentError) as refused:
        handlers.update_invoice({"invoice_id": INV, "notes": "Corrigée.",
                                 "expected_etag": ETAG})
    assert str(refused.value) == invoice_model.unreadable_amount_message(
        "amount_due", _WRITE_REFUSAL, number=NUMBER)
    assert fake.peek(f"invoices/{INV}") == before and fake.commits == []
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_a_readable_invoice_still_moves_and_voids(fake):
    _seed(fake, _invoice(status="brouillon"))
    sent = handlers.update_invoice({"invoice_id": INV, "status": "envoyée",
                                    "expected_etag": ETAG})
    assert sent["outcome"] == "applied"
    _conforms("update_invoice", sent)
    again = handlers.update_invoice({"invoice_id": INV, "status": "envoyée",
                                     "expected_etag": sent["entity"]["etag"]})
    assert again["outcome"] == "unchanged"
    voided = handlers.update_invoice(_void_args(
        expected_etag=sent["entity"]["etag"]))
    assert voided["outcome"] == "applied"
    assert voided["released_time_entry_ids"] == [f"te-{INV}"]
    _conforms("update_invoice", voided)



@pytest.mark.parametrize("value,needle", [
    (TEXT, "150,00"), (OTHER_TEXT, "1 234,56"), (b"1 234,56", "1 234,56"),
    ([57312], "57312"), ({"montant": 57312}, "57312"),
    (float("inf"), None), (float("nan"), None),
], ids=["text", "other-text", "bytes", "list", "map", "infinite", "nan"])
def test_the_money_reader_fails_naming_the_field_alone(value, needle):
    """``UnreadableAmount`` raises outside ``int()`` without exception chaining so tracebacks never quote stored values."""
    with pytest.raises(handlers.UnreadableAmount) as raised:
        handlers._money({}, "amount_paid", value)
    error = raised.value
    assert isinstance(error, ValueError)
    assert error.args == ("amount_paid",) and str(error) == "amount_paid"
    assert error.__context__ is None and error.__cause__ is None
    rendered = "".join(traceback.format_exception(error))
    assert "UnreadableAmount: amount_paid" in rendered
    if needle is not None:
        assert needle not in rendered


def test_the_money_reader_reads_what_it_always_read():
    for value in (0, 57312, -1, "57312", " 12 ", 573.12, True, None, "",
                  b"12", "0"):
        payload: dict = {}
        handlers._money(payload, "total", value)
        assert payload["total_cents"] == int(value or 0), value
        assert handlers._cents("total", value) == int(value or 0), value


def test_the_handlers_balance_and_transitions_fail_naming_the_field_alone():
    bad = _invoice(amount_paid=TEXT)
    with pytest.raises(handlers.UnreadableAmount) as balance:
        handlers._invoice_balance(bad)
    with pytest.raises(handlers.UnreadableAmount) as moves:
        handlers._connector_transitions(bad, today=TODAY)
    for raised in (balance, moves):
        assert str(raised.value) == "amount_paid"
        assert raised.value.__context__ is None
        assert "150,00" not in "".join(traceback.format_exception(raised.value))
    good = _invoice()
    assert handlers._invoice_balance(good) == invoice_model.balance_of(good) == 73584
    assert handlers._connector_transitions(good, today=TODAY) == [
        "en_retard", "annulée"]


def test_a_void_failing_after_its_commit_logs_the_field_never_the_value(
        fake, monkeypatch, caplog):
    """Post-commit failures raise ``CommittedWriteError`` and log only field names in ERROR tracebacks."""
    _seed(fake, _invoice(status="brouillon"))
    door = invoice_model.void_invoice_report

    def _console_edit_then_void(*args, **kwargs):
        fake.external_write(f"invoices/{INV}", {
            **fake.peek(f"invoices/{INV}"), "amount_due": TEXT})
        return door(*args, **kwargs)

    monkeypatch.setattr(invoice_model, "void_invoice_report",
                        _console_edit_then_void)
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.CommittedWriteError):
        handlers.update_invoice(_void_args())
    assert fake.peek(f"invoices/{INV}")["status"] == "annulée"
    (line,) = [r for r in caplog.records
               if r.getMessage() == "mcp write failed after its commit point"]
    assert line.exc_info is not None and line.levelno == logging.ERROR
    assert "UnreadableAmount: amount_due" in logging.Formatter().format(line)
    _assert_no_record_carries(caplog, *_SEARCHED)


def test_a_send_failing_after_its_commit_on_a_tax_amount_logs_the_field(
        fake, caplog):
    _seed(fake, _invoice(status="brouillon", gst_amount=TEXT))
    with caplog.at_level(logging.DEBUG), pytest.raises(
            tools.CommittedWriteError):
        handlers.update_invoice({"invoice_id": INV, "status": "envoyée",
                                 "expected_etag": ETAG})
    assert fake.peek(f"invoices/{INV}")["status"] == "envoyée"
    (line,) = [r for r in caplog.records
               if r.getMessage() == "mcp write failed after its commit point"]
    assert "UnreadableAmount: gst_amount" in logging.Formatter().format(line)
    _assert_no_record_carries(caplog, *_SEARCHED)



@pytest.fixture
def rpc(fake, monkeypatch):
    monkeypatch.setattr(store, "get_token",
                        lambda h: _token_doc("athena:read athena:write"))
    monkeypatch.setattr(store, "stamp_token_last_used", lambda h: None)
    bearer.reset_brake_state()
    client = _make_app().test_client()
    ids = itertools.count(1)

    def _call(name: str, arguments: dict) -> dict:
        return _rpc(client, {
            "jsonrpc": "2.0", "id": next(ids), "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }).get_json()

    yield _call
    bearer.reset_brake_state()


def test_no_log_record_carries_the_stored_value_on_any_path(fake, rpc, caplog):
    """All connector read and write paths reject unreadable amounts by field name without logging stored values."""
    _seed(fake, _invoice(amount_paid=TEXT))
    _seed(fake, _invoice(id="inv-draft", invoice_number="2031-F042",
                         status="brouillon", amount_due=OTHER_TEXT))
    before = {path: fake.peek(path) for path in (
        f"invoices/{INV}", "invoices/inv-draft", f"timeentries/te-{INV}",
        "timeentries/te-inv-draft")}
    calls = [
        ("get_invoice", {"invoice_id": INV}),
        ("get_invoice", {"invoice_id": "inv-draft"}),
        ("list_invoices", {}),
        ("list_invoices", {"dossier_id": "dos-41"}),
        ("get_billing_snapshot", {}),
        ("update_invoice", {"invoice_id": INV, "status": "envoyée",
                            "expected_etag": ETAG}),
        ("update_invoice", {"invoice_id": INV, "status": "en_retard",
                            "expected_etag": ETAG}),
        ("update_invoice", _void_args()),
        ("update_invoice", {"invoice_id": "inv-draft", "status": "envoyée",
                            "expected_etag": ETAG}),
        ("update_invoice", {"invoice_id": "inv-draft", "notes": "Corrigée.",
                            "expected_etag": ETAG}),
        ("update_invoice", _void_args(invoice_id="inv-draft")),
    ]
    with caplog.at_level(logging.DEBUG):
        for name, arguments in calls:
            body = rpc(name, arguments)
            assert "error" not in body, (name, arguments, body)
            assert body["result"]["isError"] is True, (name, arguments, body)
            message = body["result"]["content"][0]["text"]
            assert "illisible" in message and "doit d'abord être réparée" in (
                message), (name, message)
            for needle in _SEARCHED:
                assert needle not in message
    assert {path: fake.peek(path) for path in before} == before
    _assert_no_record_carries(caplog, *_SEARCHED)
    refused = [r.json_fields for r in caplog.records
               if getattr(r, "json_fields", {}).get("event") == "mcp_write_refused"]
    assert [f["reason"] for f in refused] == ["invoice_refused"] * 6



@pytest.mark.parametrize("field,value", [
    ("amount_due", "150,00 $"), ("amount_paid", "1 234,56"),
    ("amount_paid", None), ("amount_paid", ""), ("amount_due", float("inf")),
    ("amount_due", float("nan")), ("amount_paid", ["150,00 $"]),
], ids=["due-text", "paid-text", "paid-none", "paid-empty", "due-inf",
        "due-nan", "paid-list"])
def test_balance_of_names_the_field_and_chains_no_value(field, value):
    import traceback
    invoice = {"amount_due": 10000, "amount_paid": 2500, field: value}
    with pytest.raises(invoice_model.UnreadableAmount) as raised:
        invoice_model.balance_of(invoice)
    assert str(raised.value) == field
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None
    rendered = "".join(traceback.format_exception(raised.value))
    assert "150,00" not in rendered and "1 234,56" not in rendered
    assert isinstance(raised.value, ValueError)
    assert handlers.UnreadableAmount is invoice_model.UnreadableAmount
    assert invoice_model.balance_of({"amount_due": 10000}) == 10000
    assert invoice_model.balance_of(
        {"amount_due": 10000, "amount_paid": 2500}) == 7500
