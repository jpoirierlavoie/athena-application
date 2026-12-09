"""Active template designation (active_for): transactional exclusivity, no recency fallback, web-only designation."""

import ast
import io
import os
import pathlib
import re
import sys
import zipfile
from datetime import datetime, timezone
from unittest import mock

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import models.doc_template as tpl
    import routes.doc_templates as rdt
    import routes.invoices as ri
    import routes.notes as rn
    import services.note_honoraires as nh
    from models import concurrency

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402
from tests._fake_gcs import FakeBucket  # noqa: E402
from tz import to_mtl  # noqa: E402
from utils.icons import ms  # noqa: E402

UID = "kX9pQ2rT7vW1yZ3bD5fH8jL0nP4s"
UTC = timezone.utc
_ETAG_INPUT = re.compile(r'name="expected_etag" value="([^"]*)"')

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="xml" ContentType="application/xml"/></Types>'
)


def docx(text: str) -> bytes:
    body = (
        '<?xml version="1.0"?><w:document xmlns:w="http://schemas.'
        'openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r>'
        f'<w:t>{text}</w:t></w:r></w:p></w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("word/document.xml", body)
    return buf.getvalue()


@pytest.fixture()
def store(monkeypatch):
    db = install(monkeypatch, tpl)
    bucket = FakeBucket()
    monkeypatch.setattr(tpl.storage, "bucket", lambda: bucket)
    return db, bucket


def _create(name="Note", kind="note_honoraires", text="{{facture.numero}}"):
    data = docx(text)
    doc, errors = tpl.create_template(
        io.BytesIO(data), "note.docx", len(data),
        {"name": name, "category": "autre", "kind": kind}, UID)
    assert errors == [], errors
    return doc["id"]


def _seed(db, tid, *, kind="note_honoraires", updated_at=None, name=None,
          **extra):
    db.seed(f"doc_templates/{tid}", {
        **tpl._default_doc(), "id": tid, "name": name or f"Gabarit {tid}",
        "kind": kind, "category": "autre",
        "storage_path": f"users/{UID}/templates/{tid}/v1/{tid}.docx",
        "updated_at": updated_at or datetime(2026, 1, 1, tzinfo=UTC),
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "etag": f"e-{tid}", **extra,
    })


def _holders(db, kind):
    return sorted(i for i, t in db.peek_collection("doc_templates").items()
                  if t.get("active_for") == kind)

# ── 1. set_active_template / get_active_template ─────────────────────────


def test_the_designation_fields_are_absent_from_the_default_doc():
    assert not set(tpl.ACTIVE_FIELDS) & set(tpl._default_doc())

def test_designating_a_template_makes_it_the_one_its_kind_uses(store):
    db, _ = store
    tid = _create()
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    doc, errors = tpl.set_active_template(
        tid, par="juriste@example.com", expected_etag=etag)
    assert errors == []
    stored = db.peek(f"doc_templates/{tid}")
    assert stored["active_for"] == "note_honoraires"
    assert stored["active_designated_by"] == "juriste@example.com"
    assert stored["active_designated_at"] is not None
    assert stored["etag"] != etag and doc["etag"] == stored["etag"]
    assert tpl.get_active_template("note_honoraires")["id"] == tid
    assert tpl.get_note_honoraires_template()["id"] == tid
    assert tpl.get_note_template() is None


def test_designating_another_clears_the_previous_one(store):
    db, _ = store
    a, b = _create("A"), _create("B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    a_etag = db.peek(f"doc_templates/{a}")["etag"]
    tpl.set_active_template(b, par="j", expected_etag=None)
    assert _holders(db, "note_honoraires") == [b]
    a_doc = db.peek(f"doc_templates/{a}")
    assert not set(tpl.ACTIVE_FIELDS) & set(a_doc)
    assert a_doc["etag"] != a_etag
    assert tpl.get_active_template("note_honoraires")["id"] == b


def test_each_kind_has_its_own_designation(store):
    db, _ = store
    note_h, note_p = _create("NH"), _create("NP", kind="note")
    tpl.set_active_template(note_h, par="j", expected_etag=None)
    tpl.set_active_template(note_p, par="j", expected_etag=None)
    assert _holders(db, "note_honoraires") == [note_h]
    assert _holders(db, "note") == [note_p]


def test_only_one_template_is_active_even_under_racing_designations(store):
    """Racing designations resolve in transactions so at most one template stays active per kind."""
    db, _ = store
    a, b = _create("A"), _create("B")
    fired = []

    def rival(info):
        if fired or not any(p == f"doc_templates/{a}" for _op, p in info.ops):
            return
        fired.append(1)
        _, errors = tpl.set_active_template(b, par="rival", expected_etag=None)
        assert errors == []

    remove = db.add_commit_hook(rival)
    doc, errors = tpl.set_active_template(a, par="moi", expected_etag=None)
    remove()

    assert fired and errors == []
    assert _holders(db, "note_honoraires") == [a]
    assert not set(tpl.ACTIVE_FIELDS) & set(db.peek(f"doc_templates/{b}"))


def test_a_designation_racing_an_existing_holder_still_leaves_one(store):
    db, _ = store
    a, b, c = _create("A"), _create("B"), _create("C")
    tpl.set_active_template(a, par="j", expected_etag=None)
    fired = []

    def rival(info):
        if fired or not any(p == f"doc_templates/{b}" for _op, p in info.ops):
            return
        fired.append(1)
        tpl.set_active_template(c, par="rival", expected_etag=None)

    remove = db.add_commit_hook(rival)
    tpl.set_active_template(b, par="moi", expected_etag=None)
    remove()
    assert fired
    assert len(_holders(db, "note_honoraires")) == 1


def test_a_stale_designation_writes_nothing(store):
    db, _ = store
    tid = _create()
    before = db.peek(f"doc_templates/{tid}")
    doc, errors = tpl.set_active_template(tid, par="j", expected_etag="périmé")
    assert errors == [concurrency.STALE_ETAG_ERROR]
    assert db.peek(f"doc_templates/{tid}") == before


def test_an_ordinary_gabarit_cannot_be_designated(store):
    db, _ = store
    tid = _create(kind="gabarit")
    doc, errors = tpl.set_active_template(tid, par="j", expected_etag=None)
    assert errors == [tpl.NOT_SPECIAL_ERROR]
    assert "active_for" not in db.peek(f"doc_templates/{tid}")


def test_an_unknown_template_cannot_be_designated(store):
    doc, errors = tpl.set_active_template("inconnu", par="j", expected_etag=None)
    assert errors == [tpl.NOT_FOUND_ERROR]


def test_designating_the_sole_holder_again_writes_nothing(store):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    before = db.peek(f"doc_templates/{tid}")
    db.reset_logs()
    doc, errors = tpl.set_active_template(tid, par="j", expected_etag=None)
    assert errors == [] and db.peek(f"doc_templates/{tid}") == before
    assert [c for c in db.commits if c.ops] == []

def test_there_is_no_recency_fallback(store):
    db, _ = store
    _seed(db, "recent", updated_at=datetime(2026, 9, 1, tzinfo=UTC))
    assert tpl.get_active_template("note_honoraires") is None
    assert tpl.get_note_honoraires_template() is None

def test_an_edit_never_switches_the_active_template(store):
    db, _ = store
    a, b = _create("A"), _create("B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    got, errors, changed = tpl.update_template(b, {"description": "retouche"})
    assert errors == [] and changed is True
    assert tpl.get_active_template("note_honoraires")["id"] == a


def test_a_read_error_raises_and_is_not_none_designated(store, monkeypatch):
    db, _ = store
    logged = []
    monkeypatch.setattr(tpl, "log_unexpected",
                        lambda msg, **kw: logged.append((msg, kw)))
    broken = mock.Mock()
    broken.collection.return_value.where.return_value.stream.side_effect = (
        RuntimeError("503"))
    monkeypatch.setattr(tpl, "db", broken)
    with pytest.raises(tpl.TemplateReadError):
        tpl.get_active_template("note_honoraires")
    with pytest.raises(tpl.TemplateReadError):
        tpl.get_note_template()
    assert logged and logged[0][0] == "active template read failed"


def test_two_holders_pick_the_latest_designation_and_say_so(store, monkeypatch):
    db, _ = store
    logged = []
    monkeypatch.setattr(tpl, "log_unexpected",
                        lambda msg, **kw: logged.append((msg, kw)))
    _seed(db, "old", active_for="note_honoraires",
          active_designated_at=datetime(2026, 1, 1, tzinfo=UTC))
    _seed(db, "new", active_for="note_honoraires",
          active_designated_at=datetime(2026, 5, 1, tzinfo=UTC))
    assert tpl.get_active_template("note_honoraires")["id"] == "new"
    assert logged[0][0] == "several templates designated active for one kind"
    assert logged[0][1] == {"exc_info": False, "kind": "note_honoraires",
                            "count": 2}


def test_a_designation_whose_kind_no_longer_matches_is_ignored(store):
    db, _ = store
    _seed(db, "t", kind="gabarit", active_for="note_honoraires")
    assert tpl.get_active_template("note_honoraires") is None


def test_get_active_template_only_knows_the_special_kinds(store):
    with pytest.raises(ValueError):
        tpl.get_active_template("gabarit")


# ── Withdrawing designation ──────────────────────────────────────────────


def test_withdrawing_the_designation_leaves_the_kind_undesignated(store):
    """Withdrawing designation leaves no active template and never falls back to recency."""
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    doc, errors = tpl.clear_active_template(tid, expected_etag=etag)
    assert errors == []
    stored = db.peek(f"doc_templates/{tid}")
    assert not set(tpl.ACTIVE_FIELDS) & set(stored)
    assert stored["etag"] != etag and doc["etag"] == stored["etag"]
    assert tpl.get_active_template("note_honoraires") is None
    assert not tpl.is_active(stored)


def test_a_stale_withdrawal_withdraws_nothing(store):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    before = db.peek(f"doc_templates/{tid}")
    doc, errors = tpl.clear_active_template(tid, expected_etag="périmé")
    assert errors == [concurrency.STALE_ETAG_ERROR]
    assert db.peek(f"doc_templates/{tid}") == before


def test_withdrawing_a_template_that_is_not_active_is_refused(store):
    db, _ = store
    a, b = _create("A"), _create("B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    before = db.peek(f"doc_templates/{b}")
    doc, errors = tpl.clear_active_template(b, expected_etag=None)
    assert errors == [tpl.NOT_ACTIVE_ERROR]
    assert db.peek(f"doc_templates/{b}") == before
    assert _holders(db, "note_honoraires") == [a]


def test_withdrawing_an_unknown_template_is_refused(store):
    doc, errors = tpl.clear_active_template("inconnu", expected_etag=None)
    assert errors == [tpl.NOT_FOUND_ERROR]

# ── 2. Web-only designation sweep ───────────────────────────────────────


def _calls_of(name: str) -> dict[str, int]:
    found = {}
    for path in _ATHENA.rglob("*.py"):
        rel = path.relative_to(_ATHENA).as_posix()
        if rel.startswith(("tests/", "venv/", ".venv/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        n = sum(1 for node in ast.walk(tree) if isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", ""))
                == name)
        if n:
            found[rel] = n
    return found


def test_only_the_web_route_designates():
    """Only the web route sets the active template designation."""
    assert _calls_of("set_active_template") == {"routes/doc_templates.py": 1}
    for package in ("mcp", "services"):
        for path in (_ATHENA / package).rglob("*.py"):
            if path.relative_to(_ATHENA).as_posix() == "mcp/disclosure.py":
                continue
            assert "set_active_template" not in path.read_text(encoding="utf-8"), path


def test_only_the_web_route_withdraws_a_designation():
    assert _calls_of("clear_active_template") == {"routes/doc_templates.py": 1}
    for package in ("mcp", "services"):
        for path in (_ATHENA / package).rglob("*.py"):
            if path.relative_to(_ATHENA).as_posix() == "mcp/disclosure.py":
                continue
            assert "clear_active_template" not in path.read_text(encoding="utf-8"), path


def test_no_reader_selects_by_recency_any_more():
    source = (_ATHENA / "models" / "doc_template.py").read_text(encoding="utf-8")
    assert "recency_winner" not in source
    assert "_latest_template_of_kind" not in source

# ── 3. Generators ────────────────────────────────────────────────────────


def _app(*blueprints):
    app = Flask(__name__, template_folder=str(_ATHENA / "templates"),
                static_folder=str(_ATHENA / "static"))
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms, csp_nonce="n")
    app.jinja_env.filters.update(to_mtl=to_mtl)
    for bp in blueprints:
        app.register_blueprint(bp)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = UID
        s["email"] = "juriste@example.com"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return client


@pytest.fixture()
def invoice_web(monkeypatch):
    monkeypatch.setattr(nh, "get_invoice_with_items_strict", lambda iid: ({
        "id": "i1", "status": "envoyée", "dossier_id": "d1", "client_id": "",
        "invoice_number": "2026-F031",
    }, []))
    monkeypatch.setattr(nh, "template_file_bytes",
                        lambda template: pytest.fail("no template may be filled"))
    events = []
    monkeypatch.setattr(nh, "log_template_event",
                        lambda event, **kw: events.append((event, kw)))
    return _app(ri.invoices_bp), events


def test_the_invoice_note_names_the_fix_when_none_is_designated(
    invoice_web, monkeypatch
):
    web, events = invoice_web
    monkeypatch.setattr(nh, "get_active_template", lambda kind: None)
    resp = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "n&#39;est désigné comme actif" in html
    assert "désignez-en un dans Gabarits" in html
    assert events == [("generation_failed", {"reason": "no_note_template"})]


def test_the_invoice_note_says_retry_when_the_designation_is_unreadable(
    invoice_web, monkeypatch
):
    web, events = invoice_web

    def unreadable(kind):
        raise tpl.TemplateReadError(kind)

    monkeypatch.setattr(nh, "get_active_template", unreadable)
    resp = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "lecture impossible" in html and "réessayez" in html
    assert "désignez-en un" not in html
    assert events == [("generation_failed", {"reason": "template_read_failed"})]

def test_the_invoice_route_reads_the_real_designation(store, invoice_web):
    db, _ = store
    web, events = invoice_web
    _seed(db, "recent", updated_at=datetime(2026, 9, 1, tzinfo=UTC))
    resp = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})
    assert "désignez-en un dans Gabarits" in resp.get_data(as_text=True)


@pytest.fixture()
def note_web(monkeypatch):
    monkeypatch.setattr(rn, "get_note", lambda nid: {
        "id": "n1", "title": "Note", "dossier_id": "", "content": "x"})
    return _app(rn.notes_bp)


@pytest.mark.parametrize("answer, code", [
    (lambda: None, "aucun_gabarit"),
    ("raise", "lecture_impossible"),
])
def test_the_note_print_distinguishes_none_from_unreadable(
    note_web, monkeypatch, answer, code
):
    import models.doc_template as model

    if answer == "raise":
        def answer():
            raise model.TemplateReadError("note")

    monkeypatch.setattr(model, "get_note_template", answer)
    monkeypatch.setattr(model, "get_template_bytes",
                        lambda tid: pytest.fail("no template may be filled"))
    resp = note_web.post("/notes/n1/gabarit-docx")
    assert resp.status_code == 302
    assert f"gabarit_erreur={code}" in resp.headers["Location"]
    assert code in rn._GABARIT_ERRORS
    if code == "aucun_gabarit":
        assert "désigné comme actif" in rn._GABARIT_ERRORS[code]
    else:
        assert "lecture impossible" in rn._GABARIT_ERRORS[code]

# ── 4. Web screens ───────────────────────────────────────────────────────


@pytest.fixture()
def web(store):
    return _app(rdt.doc_templates_bp)


def test_the_detail_page_offers_the_designation_with_the_version_shown(
    store, web
):
    db, _ = store
    tid = _create()
    html = web.get(f"/gabarits/{tid}").get_data(as_text=True)
    assert "Désigner comme gabarit actif" in html
    assert "Aucun gabarit « Note d&#39;honoraires » n'est désigné" in html
    assert db.peek(f"doc_templates/{tid}")["etag"] in _ETAG_INPUT.findall(html)
    assert ">Actif<" not in html


def test_designating_from_the_page_designates_and_says_so(store, web):
    db, _ = store
    tid = _create()
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    resp = web.post(f"/gabarits/{tid}/activer", data={"expected_etag": etag})
    assert resp.status_code == 302
    assert _holders(db, "note_honoraires") == [tid]
    assert (db.peek(f"doc_templates/{tid}")["active_designated_by"]
            == "juriste@example.com")
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "est désormais le gabarit actif" in page
    assert ">Actif<" in page
    assert "Désigner comme gabarit actif" not in page


def test_a_stale_designation_button_designates_nothing_and_says_why(store, web):
    db, _ = store
    tid = _create()
    resp = web.post(f"/gabarits/{tid}/activer",
                    data={"expected_etag": "11111111-2222-4333-8444-555555555555"})
    assert resp.status_code == 302
    assert _holders(db, "note_honoraires") == []
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Rien n&#39;a été désigné" in page


def test_a_double_tap_on_designate_does_not_say_designate_it_again(store, web):
    """Double-tap on designate with stale etag does not prompt to designate an already active template."""
    db, _ = store
    tid = _create()
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    first = web.post(f"/gabarits/{tid}/activer", data={"expected_etag": etag})
    assert "message=" in first.headers["Location"]
    second = web.post(f"/gabarits/{tid}/activer", data={"expected_etag": etag})
    assert second.status_code == 302
    assert "erreur=" not in second.headers["Location"]
    page = web.get(second.headers["Location"]).get_data(as_text=True)
    assert "déjà le gabarit actif" in page and "rien n&#39;a été modifié" in page
    assert "désignez-le de nouveau" not in page
    assert _holders(db, "note_honoraires") == [tid]


def test_the_active_template_offers_to_withdraw_with_the_version_shown(
    store, web
):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    html = web.get(f"/gabarits/{tid}").get_data(as_text=True)
    assert "Retirer la désignation" in html
    assert f"/gabarits/{tid}/retirer-designation" in html
    assert db.peek(f"doc_templates/{tid}")["etag"] in _ETAG_INPUT.findall(html)
    # An undesignated template offers « Désigner », never « Retirer ».
    other = _create("B")
    assert "Retirer la désignation" not in web.get(
        f"/gabarits/{other}").get_data(as_text=True)


def test_withdrawing_from_the_page_withdraws_and_says_generation_refuses(
    store, web
):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    resp = web.post(f"/gabarits/{tid}/retirer-designation",
                    data={"expected_etag": etag})
    assert resp.status_code == 302
    assert _holders(db, "note_honoraires") == []
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "n&#39;est plus le gabarit actif des « Note d&#39;honoraires »" in page
    assert "cette génération est refusée" in page
    assert "Désigner comme gabarit actif" in page
    assert ">Actif<" not in page


def test_a_stale_withdrawal_button_withdraws_nothing_and_says_why(store, web):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    resp = web.post(f"/gabarits/{tid}/retirer-designation",
                    data={"expected_etag": "11111111-2222-4333-8444-555555555555"})
    assert _holders(db, "note_honoraires") == [tid]
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "n&#39;a PAS été retirée" in page


def test_a_double_tap_on_withdraw_says_nothing_changed(store, web):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    first = web.post(f"/gabarits/{tid}/retirer-designation",
                     data={"expected_etag": etag})
    assert "message=" in first.headers["Location"]
    second = web.post(f"/gabarits/{tid}/retirer-designation",
                      data={"expected_etag": etag})
    assert "erreur=" not in second.headers["Location"]
    page = web.get(second.headers["Location"]).get_data(as_text=True)
    assert "déjà plus le gabarit actif" in page
    assert _holders(db, "note_honoraires") == []

def test_after_a_withdrawal_the_invoice_note_names_the_fix(store, invoice_web):
    db, _ = store
    web, events = invoice_web
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    tpl.clear_active_template(tid, expected_etag=None)
    resp = web.post("/factures/i1/note-docx", headers={"HX-Request": "true"})
    assert "désignez-en un dans Gabarits" in resp.get_data(as_text=True)
    assert events == [("generation_failed", {"reason": "no_note_template"})]

def test_a_failed_delete_says_so_on_the_page(store, web):
    db, bucket = store
    tid = _create()

    def boom(info):
        if any(op == "delete" and p == f"doc_templates/{tid}"
               for op, p in info.ops):
            raise RuntimeError("commit refusé")

    remove = db.add_commit_hook(boom)
    resp = web.post(f"/gabarits/{tid}/delete")
    remove()
    assert resp.status_code == 302
    assert db.peek(f"doc_templates/{tid}") is not None
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Erreur lors de la suppression" in page
    assert 'role="alert"' in page


@pytest.mark.parametrize("url", [
    "/gabarits/{tid}/download",
    "/gabarits/{tid}/versions/1/download",
])
def test_a_download_that_cannot_be_signed_says_so_on_the_page(
    store, web, monkeypatch, url
):
    db, _ = store
    tid = _create()
    monkeypatch.setattr(tpl, "_signed_download_url", lambda *a, **k: None)
    resp = web.get(url.format(tid=tid))
    assert resp.status_code == 302
    assert "erreur=" in resp.headers["Location"]
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "n&#39;a pas pu être téléchargé" in page
    assert "le lien de téléchargement n&#39;a pas pu être créé" in page


def test_the_page_names_the_template_the_kind_uses_now(store, web):
    db, _ = store
    a, b = _create("Papier A"), _create("Papier B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    html = web.get(f"/gabarits/{b}").get_data(as_text=True)
    assert "utilisent « Papier A »" in html


def test_an_unreadable_designation_is_never_shown_as_none(store, web, monkeypatch):
    db, _ = store
    tid = _create()

    def unreadable(kind):
        raise tpl.TemplateReadError(kind)

    monkeypatch.setattr(rdt, "get_active_template", unreadable)
    html = web.get(f"/gabarits/{tid}").get_data(as_text=True)
    assert "lecture impossible" in html
    assert "n&#39;est désigné comme actif" not in html


def test_the_list_marks_the_active_template(store, web):
    db, _ = store
    a, b = _create("A"), _create("B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    html = web.get("/gabarits/").get_data(as_text=True)
    assert html.count(">Actif<") == 1
    row_a = html[html.index(f"/gabarits/{a}"):]
    assert row_a.index(">Actif<") < row_a.index("/gabarits/", 10)


def test_restoring_from_the_page_creates_a_new_version(store, web):
    db, bucket = store
    tid = _create(text="{{facture.numero}} v1")
    v2 = docx("{{facture.numero}} v2")
    tpl.update_template(tid, {}, file_stream=io.BytesIO(v2),
                        filename="note.docx", file_size=len(v2))
    html = web.get(f"/gabarits/{tid}").get_data(as_text=True)
    assert "Version 2" in html and "en vigueur" in html
    assert "Rétablir" in html
    etag = db.peek(f"doc_templates/{tid}")["etag"]

    resp = web.post(f"/gabarits/{tid}/versions/1/retablir",
                    data={"expected_etag": etag})

    assert resp.status_code == 302
    stored = db.peek(f"doc_templates/{tid}")
    assert stored["version"] == 3
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "La version 1 a été rétablie" in page
    assert "rétablie depuis la version 1" in page


def test_a_stale_restore_button_restores_nothing(store, web):
    db, _ = store
    tid = _create(text="{{facture.numero}} v1")
    v2 = docx("{{facture.numero}} v2")
    tpl.update_template(tid, {}, file_stream=io.BytesIO(v2),
                        filename="note.docx", file_size=len(v2))
    resp = web.post(f"/gabarits/{tid}/versions/1/retablir",
                    data={"expected_etag": "11111111-2222-4333-8444-555555555555"})
    assert db.peek(f"doc_templates/{tid}")["version"] == 2
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Rien n&#39;a été rétabli" in page


def test_the_edit_form_replaces_the_file_as_a_new_version(store, web):
    db, bucket = store
    tid = _create()
    v1_path = db.peek(f"doc_templates/{tid}")["storage_path"]
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    v2 = docx("{{facture.numero}} nouvelle")
    resp = web.post(f"/gabarits/{tid}", data={
        "name": "Note", "category": "autre", "kind": "note_honoraires",
        "expected_etag": etag, "file": (io.BytesIO(v2), "note.docx"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302
    stored = db.peek(f"doc_templates/{tid}")
    assert stored["version"] == 2 and bucket.objects[stored["storage_path"]].data == v2
    assert v1_path in bucket.objects


def test_resubmitting_the_same_file_says_no_version_was_made(store, web):
    db, bucket = store
    data = docx("{{facture.numero}}")
    doc, errors = tpl.create_template(
        io.BytesIO(data), "note.docx", len(data),
        {"name": "Note", "category": "autre", "kind": "note_honoraires"}, UID)
    tid = doc["id"]
    before = db.peek(f"doc_templates/{tid}")
    resp = web.post(f"/gabarits/{tid}", data={
        "name": "Note", "category": "autre", "kind": "note_honoraires",
        "expected_etag": before["etag"],
        "file": (io.BytesIO(data), "autre-nom.docx"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302
    assert db.peek(f"doc_templates/{tid}") == before
    page = web.get(resp.headers["Location"]).get_data(as_text=True)
    assert "aucune nouvelle version n&#39;a été créée" in page


def test_the_edit_form_refuses_a_kind_change_of_the_active_template(store, web):
    db, _ = store
    tid = _create()
    tpl.set_active_template(tid, par="j", expected_etag=None)
    etag = db.peek(f"doc_templates/{tid}")["etag"]
    resp = web.post(f"/gabarits/{tid}", data={
        "name": "Note", "category": "autre", "kind": "gabarit",
        "expected_etag": etag})
    assert resp.status_code == 200
    assert "son type ne peut pas" in resp.get_data(as_text=True)
    assert db.peek(f"doc_templates/{tid}")["kind"] == "note_honoraires"


def _escape_css(cls: str) -> str:
    b = "\\"
    for raw, esc in ((b, b * 2), (":", b + ":"), (".", b + "."),
                     ("/", b + "/"), ("[", b + "["), ("]", b + "]"),
                     ("(", b + "("), (")", b + ")"), ("+", b + "+"),
                     ("#", b + "#"), (",", b + ",")):
        cls = cls.replace(raw, esc)
    return cls


def test_the_pages_use_only_compiled_classes(store, web):
    """Every class used in gabarit templates exists in the compiled stylesheet (Change Impact 6)."""
    db, _ = store
    a, b = _create("A"), _create("B")
    tpl.set_active_template(a, par="j", expected_etag=None)
    v2 = docx("{{facture.numero}} v2")
    tpl.update_template(b, {}, file_stream=io.BytesIO(v2),
                        filename="note.docx", file_size=len(v2))
    def content(url):
        # Check <main> content rendered by gabarit templates.
        html = web.get(url).get_data(as_text=True)
        start = html.index("<main")
        return html[html.index(">", start) + 1: html.index("</main>")]

    pages = [
        content(f"/gabarits/{a}?message=ok"),
        content(f"/gabarits/{b}?erreur=non"),
        content("/gabarits/"),
        content(f"/gabarits/{b}/edit"),
    ]
    assert any("Désigner comme gabarit actif" in p for p in pages)
    assert any("Rétablir" in p for p in pages)
    css = next(_ATHENA.glob("static/vendor/app.*.css")).read_text(encoding="utf-8")
    classes = {c for html in pages
               # Plain class attributes only — never an Alpine `:class`
               # binding, whose value is JavaScript, not class names.
               for block in re.findall(r'(?<![\w:-])class="([^"]+)"', html)
               for c in block.split()}
    assert classes
    absent = []
    for c in sorted(classes):
        needle = "." + _escape_css(c)
        hits = [m.end() for m in re.finditer(re.escape(needle), css)]
        if not any(i >= len(css) or not (css[i].isalnum() or css[i] in "-_\\")
                   for i in hits):
            absent.append(c)
    assert not absent, absent
