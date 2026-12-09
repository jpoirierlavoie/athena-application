"""Concurrence optimiste dans les modèles et gestionnaires MCP sur faux Firestore :
vérification d'etag en transaction, refus [STALE_ETAG_ERROR] et chemin sans etag."""

import contextvars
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
    import dav.sync as dav_sync
    import mcp.handlers as handlers
    import mcp.tools as tools
    import mcp.write_support as write_support
    from models import admin_ledger as admin_ledger_model
    from models import concurrency
    from models import doc_template as doc_template_model
    from models import document as document_model
    from models import dossier as dossier_model
    from models import expense as expense_model
    from models import folder as folder_model
    from models import hearing as hearing_model
    from models import invoice as invoice_model
    from models import note as note_model
    from models import partie as partie_model
    from models import protocol as protocol_model
    from models import revision as revision_model
    from models import task as task_model
    from models import time_entry as time_entry_model
    from models import audit_event as audit_event_model
    from models import trust as trust_model
    from models import transcription_reunion as tr_model

from tests._fake_firestore import install  # noqa: E402

UTC = timezone.utc
DT = datetime(2026, 3, 4, tzinfo=UTC)
STALE = [concurrency.STALE_ETAG_ERROR]
_MODULES = (partie_model, dossier_model, time_entry_model, expense_model,
            note_model, task_model, document_model)


@pytest.fixture
def db(monkeypatch):
    # models.revision, trust, and audit_event share the fake store.
    return install(monkeypatch, *_MODULES, revision_model, trust_model,
                   audit_event_model)



def _partie(db):
    doc, errors = partie_model.create_partie(
        {"type": "individual", "contact_role": "client",
         "first_name": "Jean", "last_name": "Tremblay"})
    assert errors == [], errors
    return doc["id"]


def _dossier(db):
    doc, errors = dossier_model.create_dossier({
        "file_number": "2026-001", "title": "Tremblay c. Lavoie",
        "clients": [{"id": "p1", "name": "Jean Tremblay",
                     "roles": ["demandeur"]}],
    })
    assert errors == [], errors
    return doc["id"]


def _partie_with_mandataire(db):
    for mid, last in (("m1", "Roy"), ("m2", "Gagnon")):
        db.seed(f"parties/{mid}", {
            **partie_model._default_doc(), "id": mid, "type": "individual",
            "contact_role": "client", "last_name": last, "etag": f"e-{mid}",
            "created_at": DT, "updated_at": DT})
    doc, errors = partie_model.create_partie(
        {"type": "individual", "contact_role": "client",
         "first_name": "Jean", "last_name": "Tremblay",
         "mandataires": [{"id": "m1", "kind": "tuteur", "notes": ""}]})
    assert errors == [], errors
    return doc["id"]


def _presumed_partie(db):
    """Contact dont l'identité a été inscrite comme présumée."""
    pid = _partie(db)
    _doc, errors = partie_model.update_kyc_status(
        pid, "identity_verified", "vérifié", source="mcp")
    assert errors == [], errors
    return pid


def _presumed_conflict_dossier(db):
    did = _dossier(db)
    _doc, errors = dossier_model.update_dossier(
        did, {"conflict_check": "vérifié"}, kyc_source="mcp")
    assert errors == [], errors
    return did


def _mandataire_ids(stored):
    return [e["id"] for e in stored.get("mandataires") or []]


def _dossier_two_clients(db):
    doc, errors = dossier_model.create_dossier({
        "file_number": "2026-001", "title": "Tremblay c. Lavoie",
        "clients": [
            {"id": "p1", "name": "Jean Tremblay", "roles": ["demandeur"]},
            {"id": "p2", "name": "Marie Tremblay", "roles": ["demandeur"]},
        ],
    })
    assert errors == [], errors
    return doc["id"]


def _time_entry(db):
    doc, errors = time_entry_model.create_time_entry({
        "dossier_id": "d1", "date": DT, "description": "Rédaction",
        "hours": 1.5, "rate": 30000, "billable": True})
    assert errors == [], errors
    return doc["id"]


def _expense(db):
    doc, errors = expense_model.create_expense({
        "dossier_id": "d1", "date": DT, "description": "Timbre",
        "amount": 5000, "category": "timbre_judiciaire", "taxable": False})
    assert errors == [], errors
    return doc["id"]


def _note(db):
    doc, errors = note_model.create_note(
        {"title": "Recherche", "content": "Premier jet.",
         "category": "recherche"})
    assert errors == [], errors
    return doc["id"]


def _task(db):
    doc, errors = task_model.create_task({"title": "Préparer la requête"})
    assert errors == [], errors
    return doc["id"]


def _time_entry_to_move(db):
    db.seed("dossiers/d2", {"id": "d2", "file_number": "2026-002",
                            "title": "Gagnon c. Roy"})
    return _time_entry(db)


def _expense_to_move(db):
    db.seed("dossiers/d2", {"id": "d2", "file_number": "2026-002",
                            "title": "Gagnon c. Roy"})
    return _expense(db)


def _document(db, **over):
    doc = {**document_model._default_doc(), "id": "doc1",
           "dossier_id": "d1", "display_name": "Lettre", "category": "autre",
           "created_at": DT, "updated_at": DT, "etag": "e0"}
    doc.update(over)
    db.seed("documents/doc1", doc)
    return "doc1"


def _analysed_document(db):
    return _document(db, analyse={"sous_nature": "CAB_MEMO", "resume": "",
                                  "privileges": [], "niveau_protection": 1},
                     category="autre", category_source="analyse")


def _document_and_folder(db):
    db.seed("folders/f1", {"id": "f1", "dossier_id": "d1", "name": "Pièces",
                           "parent_folder_id": None, "order": 0})
    return _document(db)


def _presumed_document(db):
    return _document(db, category="correspondance", category_source="mcp")


def _document_with_hearing(db):
    db.seed("hearings/h1", {"id": "h1", "dossier_id": "d1", "title": "Audience"})
    return _document(db)


def _note_with_hearing(db):
    db.seed("hearings/h1", {"id": "h1", "dossier_id": "", "title": "Consultation"})
    return _note(db)


def _task_with_hearing(db):
    db.seed("hearings/h1", {"id": "h1", "dossier_id": "", "title": "Consultation"})
    return _task(db)


# (collection, factory, edit(id, **kw) -> (doc, errors), field, value)
_CASES = {
    "update_partie": ("parties", _partie,
                      lambda i, **kw: partie_model.update_partie(
                          i, {"notes": "corrigé"}, **kw),
                      "notes", "corrigé"),
    "update_dossier": ("dossiers", _dossier,
                       lambda i, **kw: dossier_model.update_dossier(
                           i, {"sommaire": "Résumé."}, **kw),
                       "sommaire", "Résumé."),
    "update_dossier_party": ("dossiers", _dossier_two_clients,
                             lambda i, **kw: dossier_model.update_dossier_party(
                                 i, "p1", roles=["défendeur"], **kw)[:2],
                             "role", "défendeur"),
    "remove_dossier_party": ("dossiers", _dossier_two_clients,
                             lambda i, **kw: dossier_model.remove_dossier_party(
                                 i, "p2", **kw)[:2],
                             "client_ids", ["p1"]),
    "add_partie_mandataire": ("parties", _partie_with_mandataire,
                              lambda i, **kw: partie_model.add_partie_mandataire(
                                  i, "m2", kind="curateur", **kw)[:2],
                              "mandataires", [
                                  {"id": "m1", "kind": "tuteur", "notes": ""},
                                  {"id": "m2", "kind": "curateur", "notes": ""},
                              ]),
    "update_partie_mandataire": ("parties", _partie_with_mandataire,
                                 lambda i, **kw: partie_model.update_partie_mandataire(
                                     i, "m1", notes="Jugement du 3 mars.", **kw)[:2],
                                 "mandataires", [
                                     {"id": "m1", "kind": "tuteur",
                                      "notes": "Jugement du 3 mars."},
                                 ]),
    "remove_partie_mandataire": ("parties", _partie_with_mandataire,
                                 lambda i, **kw: partie_model.remove_partie_mandataire(
                                     i, "m1", **kw)[:2],
                                 "mandataires", []),
    "update_kyc_status": ("parties", _partie,
                          lambda i, **kw: partie_model.update_kyc_status(
                              i, "identity_verified", "vérifié",
                              source="juriste", **kw),
                          "identity_verified", "vérifié"),
    "confirm_kyc_status": ("parties", _presumed_partie,
                           lambda i, **kw: partie_model.confirm_kyc_status(
                               i, "identity_verified", par="juriste", **kw),
                           "identity_verified_confirmed_by", "juriste"),
    "confirm_dossier_conflict_check": (
        "dossiers", _presumed_conflict_dossier,
        lambda i, **kw: dossier_model.confirm_dossier_conflict_check(
            i, par="juriste", **kw),
        "conflict_check_confirmed_by", "juriste"),
    "update_time_entry": ("timeentries", _time_entry,
                          lambda i, **kw: time_entry_model.update_time_entry(
                              i, {"description": "Révision"}, **kw),
                          "description", "Révision"),
    "update_expense": ("expenses", _expense,
                       lambda i, **kw: expense_model.update_expense(
                           i, {"description": "Timbre (corrigé)"}, **kw),
                       "description", "Timbre (corrigé)"),
    "set_time_entry_phase": ("timeentries", _time_entry,
                             lambda i, **kw: time_entry_model.set_time_entry_phase(
                                 i, "", "INT-01", **kw)[:2],
                             "sous_phase", "INT-01"),
    "set_expense_phase": ("expenses", _expense,
                          lambda i, **kw: expense_model.set_expense_phase(
                              i, "", "INT-01", **kw)[:2],
                          "sous_phase", "INT-01"),
    "move_time_entry": ("timeentries", _time_entry_to_move,
                        lambda i, **kw: time_entry_model.move_time_entry(
                            i, {"id": "d2"}, from_dossier_id="d1", **kw)[:2],
                        "dossier_id", "d2"),
    "move_expense": ("expenses", _expense_to_move,
                     lambda i, **kw: expense_model.move_expense(
                         i, {"id": "d2"}, from_dossier_id="d1", **kw)[:2],
                     "dossier_id", "d2"),
    "update_note": ("notes", _note,
                    lambda i, **kw: note_model.update_note(
                        i, {"content": "Second jet."}, **kw),
                    "content", "Second jet."),
    "update_task": ("tasks", _task,
                    lambda i, **kw: task_model.update_task(
                        i, {"priority": "haute"}, **kw),
                    "priority", "haute"),
    "update_metadata": ("documents", _document,
                        lambda i, **kw: document_model.update_metadata(
                            i, {"display_name": "Mise en demeure"}, **kw)[:2],
                        "display_name", "Mise en demeure"),
    "move_document": ("documents", _document_and_folder,
                      lambda i, **kw: document_model.move_document(
                          "d1", i, "f1", **kw)[:2],
                      "folder_id", "f1"),
    "confirmer_categorie": ("documents", _presumed_document,
                            lambda i, **kw: document_model.confirmer_categorie(
                                i, "juriste@example.com", **kw),
                            "category_source", "juriste"),
    "update_analyse": ("documents", _analysed_document,
                       lambda i, **kw: document_model.update_analyse(
                           i, {"resume": "Lettre au confrère."},
                           par="juriste", **kw),
                       None, None),
    "confirmer_analyse": ("documents", _analysed_document,
                          lambda i, **kw: document_model.confirmer_analyse(
                              i, "juriste@example.com", **kw),
                          "category_source", "juriste"),
    "record_analyse": ("documents", _document,
                       lambda i, **kw: document_model.record_analyse(
                           i, {"sous_nature": "CORR_CLIENT"}, **kw),
                       "category", "correspondance"),
    "set_document_hearing": ("documents", _document_with_hearing,
                             lambda i, **kw: document_model.set_document_hearing(
                                 i, "h1", **kw)[:2],
                             "hearing_id", "h1"),
    "set_note_hearing": ("notes", _note_with_hearing,
                         lambda i, **kw: note_model.set_note_hearing(
                             i, "h1", **kw)[:2],
                         "hearing_id", "h1"),
    "set_task_hearing": ("tasks", _task_with_hearing,
                         lambda i, **kw: task_model.set_task_hearing(
                             i, "h1", **kw)[:2],
                         "hearing_id", "h1"),
}
_ALL = pytest.mark.parametrize("case", sorted(_CASES), ids=sorted(_CASES))

# Reader getter seam where concurrent writes are injected.
_GETTERS = {
    "update_partie": (partie_model, "get_partie_strict"),
    "update_dossier": (dossier_model, "get_dossier"),
    "update_dossier_party": (dossier_model, "get_dossier"),
    "remove_dossier_party": (dossier_model, "get_dossier"),
    "add_partie_mandataire": (partie_model, "get_partie"),
    "update_partie_mandataire": (partie_model, "get_partie"),
    "remove_partie_mandataire": (partie_model, "get_partie"),
    "update_kyc_status": (partie_model, "get_partie_strict"),
    "confirm_kyc_status": (partie_model, "get_partie_strict"),
    "confirm_dossier_conflict_check": (dossier_model, "get_dossier_strict"),
    "update_time_entry": (time_entry_model, "get_time_entry"),
    "update_expense": (expense_model, "get_expense"),
    "set_time_entry_phase": (time_entry_model, "get_time_entry"),
    "set_expense_phase": (expense_model, "get_expense"),
    "move_time_entry": (time_entry_model, "get_time_entry"),
    "move_expense": (expense_model, "get_expense"),
    "update_note": (note_model, "get_note_strict"),
    "update_task": (task_model, "get_task_strict"),
    "update_metadata": (document_model, "get_document"),
    "update_analyse": (document_model, "get_document"),
    "confirmer_analyse": (document_model, "get_document"),
    "record_analyse": (document_model, "get_document"),
    "move_document": (document_model, "get_document"),
    "confirmer_categorie": (document_model, "get_document"),
    "set_document_hearing": (document_model, "get_document_strict"),
    "set_note_hearing": (note_model, "get_note_strict"),
    "set_task_hearing": (task_model, "get_task_strict"),
}

# Mutators reading solely inside their transaction (race armed at commit).
_READS_ONLY_IN_TRANSACTION = {"update_time_entry", "update_expense"}
_DOCUMENT_PARTIAL = {"update_metadata", "update_analyse", "confirmer_analyse",
                     "move_document", "confirmer_categorie", "record_analyse",
                     "set_document_hearing", "set_note_hearing", "set_task_hearing"}
_MOVES = {"move_time_entry", "move_expense"}
_RACE_AT_COMMIT = _READS_ONLY_IN_TRANSACTION | _DOCUMENT_PARTIAL | _MOVES
_CONTENT_REVISED_WITHOUT_ETAG = {"update_note"}
_SELF_GUARDED = {"update_dossier_party", "remove_dossier_party",
                 "add_partie_mandataire", "update_partie_mandataire",
                 "remove_partie_mandataire"}
_ETAG_REQUIRED = {"confirm_kyc_status", "confirm_dossier_conflict_check"}
_LEGACY_WITHOUT_ETAG = sorted(
    set(_CASES) - _RACE_AT_COMMIT - _CONTENT_REVISED_WITHOUT_ETAG
    - _SELF_GUARDED - _ETAG_REQUIRED)


def _write_kind(case):
    if case.startswith("set_") or case in _DOCUMENT_PARTIAL | _MOVES | _ETAG_REQUIRED:
        return "update"
    return "set"


def _arm_race(db, monkeypatch, case, path, rival) -> None:
    """Inject rival write between the model's read and its commit."""
    if case in _RACE_AT_COMMIT:
        def _hook(info) -> None:
            if any(p == path for _op, p in info.ops):
                remove()
                rival()

        remove = db.add_commit_hook(_hook)
        return

    module, getter_name = _GETTERS[case]
    real_getter = getattr(module, getter_name)

    def racing_getter(doc_id):
        doc = real_getter(doc_id)
        rival()
        return doc

    monkeypatch.setattr(module, getter_name, racing_getter)


def _stored_field(db, case, path):
    field = _CASES[case][3]
    stored = db.peek(path)
    if field is None:
        return stored["analyse"].get("resume")
    return stored.get(field)


def _expected_value(case):
    return _CASES[case][4] if _CASES[case][3] else "Lettre au confrère."


def _setup(db, case):
    coll, factory, edit, _f, _v = _CASES[case]
    row_id = factory(db)
    path = f"{coll}/{row_id}"
    db.reset_logs()
    return row_id, path, edit


def test_the_cases_cover_every_function_that_gained_the_keyword():
    """Derive covered mutators from model signatures so new expected_etag mutators cannot skip tests."""
    import inspect

    grown = set()
    for module in _MODULES:
        for name, fn in vars(module).items():
            if (inspect.isfunction(fn) and fn.__module__ == module.__name__
                    and "expected_etag" in inspect.signature(fn).parameters):
                grown.add(name)
    assert grown == set(_CASES)
    for name in grown:
        module, _getter = _GETTERS[name]
        param = inspect.signature(getattr(module, name)).parameters["expected_etag"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, name
        assert param.default is None, name



@_ALL
def test_a_current_etag_commits_in_one_transaction(db, case):
    row_id, path, edit = _setup(db, case)
    etag0 = db.peek(path)["etag"]

    doc, errors = edit(row_id, expected_etag=etag0)

    assert errors == [], errors
    stored = db.peek(path)
    assert _stored_field(db, case, path) == _expected_value(case)
    assert stored["etag"] != etag0
    assert doc["etag"] == stored["etag"]
    guarded = [c for c in db.commits if c.transaction is not None]
    assert len(guarded) == 1
    assert (_write_kind(case), path) in guarded[0].ops
    assert any(r.transactional and path in r.paths for r in db.reads)



@_ALL
def test_a_stale_etag_is_refused_and_nothing_is_written(db, case):
    row_id, path, edit = _setup(db, case)
    before = db.peek(path)

    doc, errors = edit(row_id, expected_etag="une-version-perimee")

    assert doc is None and errors == STALE
    assert db.peek(path) == before
    assert db.commits == []


@_ALL
def test_a_write_between_the_models_read_and_its_commit_is_refused(
    db, monkeypatch, case,
):
    """Transactional re-read rejects a concurrent write landing after the initial read."""
    row_id, path, edit = _setup(db, case)
    etag0 = db.peek(path)["etag"]
    _arm_race(db, monkeypatch, case, path, lambda: db.external_write(
        path, {**db.peek(path), "etag": "e-rival", "rival": True}))

    doc, errors = edit(row_id, expected_etag=etag0)

    assert doc is None and errors == STALE
    stored = db.peek(path)
    assert stored["etag"] == "e-rival" and stored["rival"] is True
    assert db.commits == []


@_ALL
def test_a_document_deleted_since_the_read_is_never_resurrected(
    db, monkeypatch, case,
):
    row_id, path, edit = _setup(db, case)
    etag0 = db.peek(path)["etag"]
    _arm_race(db, monkeypatch, case, path, lambda: db.external_delete(path))

    doc, errors = edit(row_id, expected_etag=etag0)

    assert doc is None and len(errors) == 1 and "introuvable" in errors[0]
    assert db.peek(path) is None
    assert db.commits == []



@pytest.mark.parametrize("case", _LEGACY_WITHOUT_ETAG, ids=_LEGACY_WITHOUT_ETAG)
def test_without_an_etag_the_write_is_the_plain_legacy_one(db, case):
    row_id, path, edit = _setup(db, case)
    db.external_write(path, {**db.peek(path), "etag": "e-rival"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    assert _stored_field(db, case, path) == _expected_value(case)
    assert all(c.transaction is None for c in db.commits)
    assert db.commits[-1].ops == ((_write_kind(case), path),)
    assert not any(r.transactional for r in db.reads)


@pytest.mark.parametrize("case", sorted(_READS_ONLY_IN_TRANSACTION),
                         ids=sorted(_READS_ONLY_IN_TRANSACTION))
def test_without_an_etag_a_billing_edit_is_last_write_wins_in_a_transaction(
    db, case,
):
    """Without etag, billing edits still read and write atomically inside one transaction."""
    row_id, path, edit = _setup(db, case)
    db.external_write(path, {**db.peek(path), "etag": "e-rival"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    assert _stored_field(db, case, path) == _expected_value(case)
    assert [c.ops for c in db.commits] == [(("set", path),)]
    assert all(c.transaction is not None for c in db.commits)
    assert db.reads and all(r.transactional for r in db.reads)
    assert doc["etag"] == db.peek(path)["etag"] != "e-rival"


@pytest.mark.parametrize("case", sorted(_DOCUMENT_PARTIAL),
                         ids=sorted(_DOCUMENT_PARTIAL))
def test_without_an_etag_a_document_write_is_partial_and_transactional(
    db, case,
):
    """Without etag, document writers run partial updates inside a transaction."""
    row_id, path, edit = _setup(db, case)
    db.external_write(path, {**db.peek(path), "etag": "e-rival",
                             "notes_internes": "Écrit ailleurs"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    stored = db.peek(path)
    assert _stored_field(db, case, path) == _expected_value(case)
    assert stored["notes_internes"] == "Écrit ailleurs"
    assert db.commits and all(c.transaction is not None for c in db.commits)
    assert ("update", path) in db.commits[-1].ops
    assert ("set", path) not in db.commits[-1].ops
    assert db.reads and all(r.transactional for r in db.reads)
    assert doc["etag"] == stored["etag"] != "e-rival"


@pytest.mark.parametrize("case", sorted(_MOVES), ids=sorted(_MOVES))
def test_without_an_etag_a_move_is_partial_and_transactional(db, case):
    """Without etag, moves run partial updates inside a transaction."""
    row_id, path, edit = _setup(db, case)
    db.external_write(path, {**db.peek(path), "etag": "e-rival",
                             "description": "Écrit ailleurs"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    stored = db.peek(path)
    assert stored["dossier_id"] == "d2"
    assert stored["dossier_file_number"] == "2026-002"
    assert stored["description"] == "Écrit ailleurs"
    assert [c.ops for c in db.commits] == [(("update", path),)]
    assert all(c.transaction is not None for c in db.commits)
    assert db.reads and all(r.transactional for r in db.reads)
    assert doc["etag"] == stored["etag"] != "e-rival"


def test_without_an_etag_a_note_content_change_carries_its_revision(db):
    """Without etag, note content changes still snapshot a revision in the same transaction."""
    row_id, path, edit = _setup(db, "update_note")
    db.external_write(path, {**db.peek(path), "etag": "e-rival"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    assert db.peek(path)["content"] == "Second jet."
    assert len(db.commits) == 1 and db.commits[0].transaction is not None
    ops = db.commits[0].ops
    assert ("set", path) in ops and len(ops) == 2
    (rev,) = db.peek_collection(f"{path}/revisions").values()
    assert rev["previous_value"] == "Premier jet."
    assert rev["previous_etag"] == "e-rival" and rev["new_etag"] == doc["etag"]


@pytest.mark.parametrize("case", sorted(_SELF_GUARDED),
                         ids=sorted(_SELF_GUARDED))
def test_without_an_etag_a_link_helper_guards_on_its_own_read(db, case):
    row_id, path, edit = _setup(db, case)
    db.external_write(path, {**db.peek(path), "etag": "e-before"})
    db.reset_logs()

    doc, errors = edit(row_id)

    assert errors == [], errors
    assert _stored_field(db, case, path) == _expected_value(case)
    guarded = [c for c in db.commits if c.transaction is not None]
    assert len(guarded) == 1 and ("set", path) in guarded[0].ops
    assert doc["etag"] == db.peek(path)["etag"] != "e-before"


@pytest.mark.parametrize("case", sorted(_SELF_GUARDED),
                         ids=sorted(_SELF_GUARDED))
def test_without_an_etag_a_link_helper_refuses_a_write_after_its_read(
    db, monkeypatch, case,
):
    row_id, path, edit = _setup(db, case)
    _arm_race(db, monkeypatch, case, path, lambda: db.external_write(
        path, {**db.peek(path), "etag": "e-rival", "rival": True}))

    doc, errors = edit(row_id)

    assert doc is None and errors == STALE
    stored = db.peek(path)
    assert stored["etag"] == "e-rival" and stored["rival"] is True
    assert db.commits == []


_NEEDS_VERSION_MESSAGE = {
    "confirm_kyc_status": partie_model.KYC_CONFIRM_NEEDS_VERSION,
    "confirm_dossier_conflict_check": dossier_model.CONFLICT_CONFIRM_NEEDS_VERSION,
}


@pytest.mark.parametrize("case", sorted(_ETAG_REQUIRED),
                         ids=sorted(_ETAG_REQUIRED))
def test_without_an_etag_a_confirmation_is_refused(db, case):
    row_id, path, edit = _setup(db, case)
    before = db.peek(path)

    doc, errors = edit(row_id)

    assert doc is None
    assert errors == [_NEEDS_VERSION_MESSAGE[case]]
    assert db.peek(path) == before and db.commits == []


def test_without_an_etag_a_note_edit_that_keeps_its_content_is_legacy(db):
    row_id, path, _edit = _setup(db, "update_note")
    doc, errors = note_model.update_note(row_id, {"title": "Titre revu"})
    assert errors == [], errors
    assert db.peek(path)["title"] == "Titre revu"
    assert all(c.transaction is None for c in db.commits)
    assert db.commits[-1].ops == (("set", path),)
    assert db.peek_collection(f"{path}/revisions") == {}
    assert "_revision_id" not in doc



_PHASE_WRITE_KEYS = {"phase", "sous_phase", "updated_at", "etag", "updated_via"}


@pytest.mark.parametrize("case", ["set_time_entry_phase", "set_expense_phase"])
def test_the_guarded_phase_write_keeps_its_shape(db, case):
    """Phase reclassifiers perform a partial update so money fields cannot move."""
    row_id, path, edit = _setup(db, case)
    before = db.peek(path)

    _doc, errors = edit(row_id, expected_etag=before["etag"])

    assert errors == []
    after = db.peek(path)
    assert db.commits[0].ops == (("update", path),)
    moved = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert moved <= _PHASE_WRITE_KEYS


@pytest.mark.parametrize("model, setter", [
    (time_entry_model, "set_time_entry_phase"),
    (expense_model, "set_expense_phase"),
])
def test_an_unchanged_phase_pair_is_answered_whatever_the_etag(
    db, model, setter,
):
    """No-op phase updates succeed regardless of etag to preserve tool replayability."""
    row_id = (_time_entry if model is time_entry_model else _expense)(db)
    fn = getattr(model, setter)
    doc, errors, changed = fn(row_id, "", "INT-01")
    assert errors == [] and changed is True
    db.reset_logs()

    doc, errors, changed = fn(row_id, "", "INT-01", expected_etag="perimee")
    assert errors == [] and changed is False
    assert doc["sous_phase"] == "INT-01"
    assert db.commits == []

    doc, errors, changed = fn(row_id, "", "AUD-01", expected_etag="perimee")
    assert doc is None and errors == STALE and changed is False
    assert db.commits == []


def test_a_trust_write_racing_a_guarded_dossier_save_is_never_clobbered(
    db, monkeypatch,
):
    """Guarded dossier save rejects concurrent trust writes via changed etag."""
    row_id, path, edit = _setup(db, "update_dossier")
    etag0 = db.peek(path)["etag"]
    real = dossier_model.get_dossier

    def racing(doc_id):
        doc = real(doc_id)
        db.external_write(path, {**db.peek(path), "trust_balance": 90000,
                                 "trust_cleared_by_client": {"p1": 90000},
                                 "etag": "e-trust"})
        return doc

    monkeypatch.setattr(dossier_model, "get_dossier", racing)
    doc, errors = edit(row_id, expected_etag=etag0)

    assert errors == STALE
    stored = db.peek(path)
    assert stored["trust_balance"] == 90000
    assert stored["trust_cleared_by_client"] == {"p1": 90000}


def test_the_legacy_dossier_save_still_refreshes_the_trust_fields(
    db, monkeypatch,
):
    """Legacy dossier save without etag refreshes trust fields inside the transaction."""
    row_id, path, edit = _setup(db, "update_dossier")
    real = dossier_model.get_dossier

    def racing(doc_id):
        doc = real(doc_id)
        db.external_write(path, {**db.peek(path), "trust_balance": 90000,
                                 "trust_balance_by_client": {"p1": 90000},
                                 "trust_cleared_by_client": {"p1": 90000},
                                 "etag": "e-trust"})
        return doc

    monkeypatch.setattr(dossier_model, "get_dossier", racing)
    doc, errors = edit(row_id)

    assert errors == []
    stored = db.peek(path)
    assert stored["sommaire"] == "Résumé."
    assert stored["trust_balance"] == 90000
    assert stored["trust_cleared_by_client"] == {"p1": 90000}


def test_a_stale_task_edit_fires_no_protocol_sync(db, monkeypatch):
    synced = []
    monkeypatch.setattr(task_model, "_sync_protocol_step",
                        lambda tid, status, **kw: synced.append((tid, status)))
    row_id = _task(db)

    _doc, errors = task_model.update_task(
        row_id, {"status": "terminée"}, expected_etag="perimee")
    assert errors == STALE and synced == []

    etag = db.peek(f"tasks/{row_id}")["etag"]
    _doc, errors = task_model.update_task(
        row_id, {"status": "terminée"}, expected_etag=etag)
    assert errors == [] and synced == [(row_id, "terminée")]


def test_a_guarded_analyse_edit_writes_journal_and_cache_together(db):
    row_id, path, edit = _setup(db, "update_analyse")
    etag0 = db.peek(path)["etag"]

    doc, errors = edit(row_id, expected_etag=etag0)

    assert errors == []
    assert len(db.commits) == 1
    ops = db.commits[0].ops
    journal = [p for k, p in ops if p.startswith(f"{path}/analyses/")]
    assert len(journal) == 1 and ("update", path) in ops
    assert db.peek(journal[0])["declenche_par"] == "juriste"


def test_a_stale_analyse_edit_leaves_no_journal_entry(db):
    row_id, path, edit = _setup(db, "update_analyse")

    _doc, errors = edit(row_id, expected_etag="perimee")

    assert errors == STALE
    assert db.peek_collection(f"{path}/analyses") == {}


def test_a_document_save_chains_its_second_write_on_the_new_etag(db):
    """Document form chains metadata save then analysis save using the new etag."""
    row_id = _analysed_document(db)
    form_etag = db.peek("documents/doc1")["etag"]

    doc, errors, changed = document_model.update_metadata(
        row_id, {"display_name": "Mise en demeure"}, expected_etag=form_etag)
    assert errors == [] and changed is True

    _stale, errors = document_model.update_analyse(
        row_id, {"resume": "x"}, par="juriste", expected_etag=form_etag)
    assert errors == STALE

    _doc, errors = document_model.update_analyse(
        row_id, {"resume": "x"}, par="juriste", expected_etag=doc["etag"])
    assert errors == []
    assert db.peek("documents/doc1")["analyse"]["resume"] == "x"



def _e2e_db(monkeypatch):
    return install(monkeypatch, *_MODULES, protocol_model, revision_model,
                   hearing_model, folder_model, doc_template_model,
                   invoice_model, admin_ledger_model, tr_model,
                   dav_sync, write_support)


def _closed_task(db):
    tid = _task(db)
    _doc, errors = task_model.update_task(tid, {"status": "terminée"})
    assert errors == [], errors
    return tid


def _analyse(db):
    did = _dossier(db)
    note, errors, created = note_model.ensure_analyse_note(did)
    assert errors == [] and created, errors
    return note["id"], did


def _protocol(db):
    did = _dossier(db)
    proto, errors = protocol_model.create_protocol(
        did, "conventionnel", DT, {"title": "Protocole"})
    assert errors == [], errors
    return proto["id"]


def _protocol_step(db):
    pid = _protocol(db)
    step, errors = protocol_model.add_step(pid, {"title": "Étape"})
    assert errors == [], errors
    return (f"{pid}/steps/{step['id']}",
            {"protocol_id": pid, "step_id": step["id"]})


def _hearing(db):
    doc, errors = hearing_model.create_hearing(
        {"title": "Rencontre", "start_datetime": DT.replace(hour=14)})
    assert errors == [], errors
    return doc["id"]


def _booking(db):
    hid = _hearing(db)
    _doc, errors = hearing_model.update_hearing(hid, {}, server_fields={
        "source": "bookings", "confirmation": "à_confirmer",
        "graph_event_id": "EVT-1", "client_email": "client@ex.com"})
    assert errors == [], errors
    return hid


def _contains(fragment: str):
    return lambda stored: fragment in stored


def _folder(db):
    did = _dossier(db)
    folder, errors = folder_model.create_folder(did, "Pièces")
    assert errors == [], errors
    return folder["id"], {"folder_id": folder["id"], "dossier_id": did,
                          "action": "rename"}


def _template(db):
    db.seed("doc_templates/tpl1", {
        **doc_template_model._default_doc(), "id": "tpl1", "name": "Lettre",
        "category": "correspondance", "kind": "gabarit",
        "filename": "lettre.docx", "file_size": 10, "sha256": "0" * 64,
        "storage_path": "users/kX9pQ2rT7vW1yZ3bD5fH8jL0nP4s/templates/tpl1/v1/"
                        "lettre.docx",
        "created_at": DT, "updated_at": DT, "etag": "e0"})
    return "tpl1"


def _draft_invoice(db):
    db.seed("invoices/inv1", {
        **invoice_model._default_doc(), "id": "inv1",
        "invoice_number": "2026-F031", "dossier_id": "d1",
        "status": "brouillon", "date": DT, "due_date": DT,
        "created_at": DT, "updated_at": DT, "etag": "e0"})
    return "inv1"


def _dossier_party(db):
    did = _dossier(db)
    return did, {"action": "update", "dossier_id": did, "partie_id": "p1"}


def _roles_of_first_client(roles: list):
    return lambda clients: clients[0]["roles"] == roles


def _represented(db):
    pid = _partie_with_mandataire(db)
    return pid, {"action": "update", "partie_id": pid,
                 "mandataire_partie_id": "m1"}


def _notes_of_m1(notes: str):
    return lambda entries: [e["notes"] for e in entries
                            if e["id"] == "m1"] == [notes]


def _kyc_client(db):
    pid = _partie(db)
    return pid, {"partie_id": pid, "check": "identity"}


def _staged_transcript(db):
    doc, errors = tr_model.upsert_staged_transcription(
        "h1",
        online_meeting_id="om-1",
        has_insights=True,
        copilot_markdown="## Décisions\n- Suivi.",
    )
    assert errors == [] and doc is not None, errors
    return "h1"


def _admin_entry(db):
    db.seed("admin_accounts/ops1", {
        "id": "ops1", "name": "Opérations", "status": "actif",
        "account_type": "opérations", "ledger_balance": 0})
    entry, errors = admin_ledger_model.create_transaction({
        "account_id": "ops1", "kind": "dépense", "category": "loyer",
        "amount": 11498, "method": "virement", "counterparty": "Immeubles X",
        "date": DT, "net_amount": 10000, "gst_amount": 500,
        "qst_amount": 998, "description": "Loyer", "reference": "",
        "supplier_invoice_ref": ""})
    assert errors == [], errors
    return entry["id"]


# tool -> (collection, factory, id_key, arguments, (field, stored_value))
_HANDLER_CASES = {
    "update_partie": ("parties", _partie, "partie_id",
                      {"notes": "corrigé"}, ("notes", "corrigé")),
    "update_dossier": ("dossiers", _dossier, "dossier_id",
                       {"sommaire": "Résumé."}, ("sommaire", "Résumé.")),
    "update_time_entry": ("timeentries", _time_entry, "time_entry_id",
                          {"description": "Révision"},
                          ("description", "Révision")),
    "update_expense": ("expenses", _expense, "expense_id",
                       {"description": "Timbre (corrigé)"},
                       ("description", "Timbre (corrigé)")),
    "update_task": ("tasks", _task, "task_id",
                    {"title": "Titre révisé"}, ("title", "Titre révisé")),
    "reopen_task": ("tasks", _closed_task, "task_id",
                    {"status": "en_cours"}, ("status", "en_cours")),
    "update_note": ("notes", _note, "note_id",
                    {"title": "Titre révisé"}, ("title", "Titre révisé")),
    "edit_analyse": ("notes", _analyse, "dossier_id",
                     {"operations": [{"bloc": "C", "mode": "append",
                                      "content": "Ajout de Claude."}]},
                     ("content", _contains("Ajout de Claude."))),
    "update_protocol": ("protocols", _protocol, "protocol_id",
                        {"notes": "Suivi"}, ("notes", "Suivi")),
    "update_protocol_step": ("protocols", _protocol_step, None,
                             {"notes": "Suivi"}, ("notes", "Suivi")),
    "update_hearing": ("hearings", _hearing, "hearing_id",
                       {"notes": "Suivi"}, ("notes", "Suivi")),
    "decide_rendez_vous": ("hearings", _booking, "hearing_id",
                           {"action": "confirmer", "lier_partie": False,
                            "idempotency_key": "cle-decision-e2e"},
                           ("confirmation", "")),
    "decide_meeting_transcript": ("meeting_transcripts", _staged_transcript,
                                  "hearing_id",
                                  {"action": "ecarter",
                                   "idempotency_key": "cle-transcription-e2e"},
                                  ("status", "ecartee")),
    "update_document": ("documents", _document, "document_id",
                        {"display_name": "Mise en demeure"},
                        ("display_name", "Mise en demeure")),
    "record_document_analysis": ("documents", _document, "document_id",
                                 {"sous_nature": "CORR_CLIENT"},
                                 ("category", "correspondance")),
    "manage_folder": ("folders", _folder, None,
                      {"name": "Expertises"}, ("name", "Expertises")),
    "update_template": ("doc_templates", _template, "template_id",
                        {"name": "Lettre révisée"}, ("name", "Lettre révisée")),
    "update_invoice": ("invoices", _draft_invoice, "invoice_id",
                       {"notes": "Corrigées"}, ("notes", "Corrigées")),
    "update_dossier_party": ("dossiers", _dossier_party, None,
                             {"roles": ["intimé"]},
                             ("clients", _roles_of_first_client(["intimé"]))),
    "update_partie_mandataire": ("parties", _represented, None,
                                 {"notes": "Procuration notariée"},
                                 ("mandataires",
                                  _notes_of_m1("Procuration notariée"))),
    "record_kyc_status": ("parties", _kyc_client, None,
                          {"status": "vérifié"},
                          ("identity_verified", "vérifié")),
    "update_admin_entry": ("admin_transactions", _admin_entry, "tx_id",
                           {"description": "Révision",
                            "idempotency_key": "cle-admin-e2e"},
                           ("description", "Révision")),
}
_E2E = pytest.mark.parametrize("tool", sorted(_HANDLER_CASES),
                               ids=sorted(_HANDLER_CASES))

_SECOND_ARGS = {
    "reopen_task": {"status": "à_faire"},
    "update_dossier_party": {"roles": ["intervenant"]},
    "update_partie_mandataire": {"notes": "Procuration révoquée"},
    "record_kyc_status": {"status": "identifié"},
    "edit_analyse": {"operations": [{"bloc": "D", "mode": "append",
                                     "content": "Deuxième version"}]},
    "update_admin_entry": {"description": "Deuxième version",
                           "idempotency_key": "cle-admin-e2e-bis"},
    "record_document_analysis": {"sous_nature": "JUG_JUGEMENT"},
}

# Tools requiring expected_etag for destructive/prose/ledger edits.
_ETAG_DEMANDED = {"edit_analyse", "decide_rendez_vous",
                  "decide_meeting_transcript", "update_invoice",
                  "update_admin_entry"}

_SINGLE_DECISION = {"decide_rendez_vous", "decide_meeting_transcript"}

_HANDLER_GETTERS = {
    "update_partie": (partie_model, "get_partie_strict"),
    "update_dossier": (dossier_model, "get_dossier"),
    "update_time_entry": (time_entry_model, "get_time_entry_strict"),
    "update_expense": (expense_model, "get_expense_strict"),
    "update_task": (task_model, "get_task_strict"),
    "reopen_task": (task_model, "get_task_strict"),
    "update_note": (note_model, "get_note_strict"),
    "edit_analyse": (note_model, "find_analyse_note_strict"),
    "update_protocol": (protocol_model, "get_protocol_strict"),
    "update_protocol_step": (protocol_model, "get_protocol_strict"),
    "update_hearing": (hearing_model, "get_hearing_strict"),
    "decide_rendez_vous": (hearing_model, "get_hearing_strict"),
    "decide_meeting_transcript": (tr_model, "get_transcription_strict"),
    "update_document": (document_model, "get_document_strict"),
    "record_document_analysis": (document_model, "get_document_strict"),
    "manage_folder": (folder_model, "list_dossier_folders"),
    "update_template": (doc_template_model, "get_template"),
    "update_invoice": (invoice_model, "get_invoice_strict"),
    "update_dossier_party": (dossier_model, "get_dossier"),
    "update_partie_mandataire": (partie_model, "get_partie"),
    "record_kyc_status": (partie_model, "get_partie"),
    "update_admin_entry": (admin_ledger_model, "get_transaction_strict"),
}


def _e2e_setup(db, tool):
    coll, factory, id_key, extra, _expect = _HANDLER_CASES[tool]
    made = factory(db)
    row_id, arg_id = made if isinstance(made, tuple) else (made, made)
    path = f"{coll}/{row_id}"
    db.reset_logs()
    ids = arg_id if isinstance(arg_id, dict) else {id_key: arg_id}
    return path, {**ids, **extra}


def _stored_as_expected(stored, expected) -> bool:
    return expected(stored) if callable(expected) else stored == expected


def _row_commits(db, path):
    return [c for c in db.commits if any(p == path for _k, p in c.ops)]


def test_the_handler_cases_are_the_tools_that_accept_an_etag():
    accepting = {
        n for n, spec in tools.TOOLS.items()
        if spec.get("concurrency") in (tools.CONCURRENCY_OPTIONAL,
                                       tools.CONCURRENCY_REQUIRED)
    }
    assert accepting == set(_HANDLER_CASES) == set(_HANDLER_GETTERS)


@_E2E
def test_a_stale_expected_etag_is_refused_and_nothing_is_written(
    monkeypatch, tool,
):
    db = _e2e_db(monkeypatch)
    path, args = _e2e_setup(db, tool)
    before = db.peek(path)

    with pytest.raises(tools.ToolArgumentError) as excinfo:
        getattr(handlers, tool)({**args, "expected_etag": "une-autre-version"})

    assert excinfo.value.reason == "stale_etag"
    message = str(excinfo.value)
    assert "Rien n'a été écrit" in message
    for reader in tools.TOOLS[tool]["etag_readers"]:
        assert reader in message
    assert before["etag"] not in message
    assert "Relisez l'enregistrement" in message
    assert "Relisez-le" not in message and "Relisez-la" not in message
    assert db.peek(path) == before
    assert _row_commits(db, path) == []


@_E2E
def test_the_current_etag_writes_as_the_connector_and_hands_back_the_new_one(
    monkeypatch, tool,
):
    db = _e2e_db(monkeypatch)
    path, args = _e2e_setup(db, tool)
    etag0 = db.peek(path)["etag"]
    field, value = _HANDLER_CASES[tool][4]

    payload = getattr(handlers, tool)({**args, "expected_etag": etag0})

    stored = db.peek(path)
    assert _stored_as_expected(stored[field], value), stored[field]
    assert stored["updated_via"] == "mcp"
    assert stored["etag"] != etag0
    assert payload["entity"]["etag"] == stored["etag"]
    (commit,) = _row_commits(db, path)
    assert commit.transaction is not None


@_E2E
def test_without_an_etag_the_handler_guards_its_own_read(monkeypatch, tool):
    """Without expected_etag, the handler guards against its own read."""
    db = _e2e_db(monkeypatch)
    path, args = _e2e_setup(db, tool)
    if tool in _ETAG_DEMANDED:
        before = db.peek(path)
        with pytest.raises(tools.ToolArgumentError, match="expected_etag"):
            getattr(handlers, tool)(dict(args))
        assert db.peek(path) == before
        assert _row_commits(db, path) == []
        return
    module, name = _HANDLER_GETTERS[tool]
    real = getattr(module, name)
    fired = []

    def racing(*a, **kw):
        result = real(*a, **kw)
        if not fired:
            fired.append(True)
            db.external_write(path, {**db.peek(path), "etag": "e-rival",
                                     "rival": True})
        return result

    monkeypatch.setattr(module, name, racing)
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        getattr(handlers, tool)(dict(args))

    assert fired and excinfo.value.reason == "stale_etag"
    stored = db.peek(path)
    assert stored["etag"] == "e-rival" and stored["rival"] is True
    assert _row_commits(db, path) == []


@_E2E
def test_a_chained_edit_presents_the_etag_the_first_one_returned(
    monkeypatch, tool,
):
    db = _e2e_db(monkeypatch)
    path, args = _e2e_setup(db, tool)
    first_args = dict(args)
    if tool in _ETAG_DEMANDED:
        first_args["expected_etag"] = db.peek(path)["etag"]
    first = getattr(handlers, tool)(first_args)
    etag1 = first["entity"]["etag"]
    assert etag1 == db.peek(path)["etag"]

    if tool in _SINGLE_DECISION:
        second = getattr(handlers, tool)({
            **args, "expected_etag": etag1,
            "idempotency_key": "cle-decision-e2e-bis"})
        assert second["changed"] is False
        assert second["entity"]["etag"] == etag1 == db.peek(path)["etag"]
        return

    if tool in _SECOND_ARGS:
        second_args = {**args, **_SECOND_ARGS[tool]}
    elif tool.startswith("set_"):
        second_args = {**args, "sous_phase": "AUD-01"}
    else:
        field = _HANDLER_CASES[tool][4][0]
        second_args = {**args, field: "Deuxième version"}
    second = getattr(handlers, tool)({**second_args, "expected_etag": etag1})
    assert second["entity"]["etag"] == db.peek(path)["etag"] != etag1



def _dossier_with_parties(db):
    doc, errors = dossier_model.create_dossier({
        "file_number": "2026-002", "title": "Tremblay c. Lavoie",
        "clients": [{"id": "p1", "name": "Jean Tremblay",
                     "roles": ["demandeur"]}],
        "opposing_parties": [{"id": "p2", "name": "Paul Lavoie",
                              "roles": ["défendeur"]}],
    })
    assert errors == [], errors
    return doc["id"]


# tool -> (collection, factory, arguments(id), getter, rival_fields, stored_field)
#         the stored field a successful call writes)
_OWN_READ_CASES = {
    "append_to_note": (
        "notes", _note, lambda i: {"note_id": i, "content": "Suite."},
        (note_model, "get_note_strict"), {"content": "Réécrite au téléphone."},
        "content"),
    "complete_task": (
        "tasks", _task, lambda i: {"task_id": i},
        (task_model, "get_task_strict"), {"status": "annulée"},
        "status"),
    "complete_dossier": (
        "dossiers", _dossier_with_parties,
        lambda i: {"dossier_id": i, "sommaire": "Rempli par Claude."},
        (dossier_model, "get_dossier"), {"sommaire": "Écrit dans l'appli."},
        "sommaire"),
    "reverse_register_entry": (
        "admin_transactions", _admin_entry,
        lambda i: {"register": "admin", "tx_id": i, "reason": "Doublon",
                   "idempotency_key": "cle-contrepassation-lecture"},
        (admin_ledger_model, "get_transaction_strict"),
        {"status": "compensée", "cleared_date": DT},
        "reversed_by_id"),
    "record_signification": (
        "dossiers", _dossier_with_parties,
        lambda i: {"dossier_id": i, "partie_id": "p2",
                   "date": "2026-07-15", "mode": "huissier"},
        (dossier_model, "get_dossier"), {"rival": True},
        "significations"),
    "record_prescription_event": (
        "dossiers", _dossier_with_parties,
        lambda i: {"dossier_id": i, "type": "interruption_depot",
                   "date": "2026-05-15"},
        (dossier_model, "get_dossier"), {"rival": True},
        "prescription_events"),
}
_OWN = pytest.mark.parametrize("tool", sorted(_OWN_READ_CASES),
                               ids=sorted(_OWN_READ_CASES))


def _own_setup(monkeypatch, tool):
    db = _e2e_db(monkeypatch)
    coll, factory, make_args, *_rest = _OWN_READ_CASES[tool]
    row_id = factory(db)
    db.reset_logs()
    return db, f"{coll}/{row_id}", make_args(row_id)


def test_the_own_read_cases_are_the_writes_that_rewrite_what_they_read():
    """Own-read cases cover every read-modify-write tool that accepts no expected_etag."""
    for tool in _OWN_READ_CASES:
        assert "expected_etag" not in tools.TOOLS[tool]["input_schema"][
            "properties"], tool
    assert not set(_OWN_READ_CASES) & set(_HANDLER_CASES)


@_OWN
def test_a_write_racing_the_handlers_read_is_refused_never_erased(
    monkeypatch, tool,
):
    db, path, args = _own_setup(monkeypatch, tool)
    _c, _f, _a, (module, name), rival, _field = _OWN_READ_CASES[tool]
    real = getattr(module, name)
    fired = []

    def racing(*a, **kw):
        result = real(*a, **kw)
        if not fired:
            fired.append(True)
            db.external_write(path, {**db.peek(path), **rival,
                                     "etag": "e-rival"})
        return result

    monkeypatch.setattr(module, name, racing)
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        getattr(handlers, tool)(dict(args))

    assert fired and excinfo.value.reason == "stale_etag"
    message = str(excinfo.value)
    assert "Rien n'a été écrit" in message and "renvoyez l'appel" in message
    assert "etag actuel" not in message
    stored = db.peek(path)
    assert stored["etag"] == "e-rival"
    for key, value in rival.items():
        assert stored[key] == value
    assert _row_commits(db, path) == []


@_OWN
def test_without_a_race_the_guarded_write_commits_once(monkeypatch, tool):
    db, path, args = _own_setup(monkeypatch, tool)
    before = db.peek(path)
    field = _OWN_READ_CASES[tool][5]

    getattr(handlers, tool)(dict(args))

    stored = db.peek(path)
    assert stored[field] != before.get(field)
    assert stored["updated_via"] == "mcp"
    (commit,) = _row_commits(db, path)
    assert commit.transaction is not None


def test_two_parallel_significations_both_survive_or_one_is_refused(
    monkeypatch,
):
    """Parallel signification calls either preserve both entries or refuse the loser."""
    db, path, args = _own_setup(monkeypatch, "record_signification")
    real = dossier_model.get_dossier
    state = {"reads": 0}

    def interleaved(dossier_id):
        doc = real(dossier_id)
        state["reads"] += 1
        if state["reads"] == 1:
            # Run parallel call in a fresh provenance context so commits do not leak upward.
            monkeypatch.setattr(dossier_model, "get_dossier", real)
            contextvars.Context().run(handlers.record_signification, {
                **args, "partie_id": "p1", "date": "2026-07-16"})
            monkeypatch.setattr(dossier_model, "get_dossier", interleaved)
        return doc

    monkeypatch.setattr(dossier_model, "get_dossier", interleaved)
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        handlers.record_signification(dict(args))
    assert excinfo.value.reason == "stale_etag"
    (kept,) = db.peek(path)["significations"]
    assert kept["partie_id"] == "p1"

    handlers.record_signification(dict(args))
    assert {s["partie_id"] for s in db.peek(path)["significations"]} == {
        "p1", "p2"}



@pytest.mark.parametrize("creator, editor, id_key, edit", [
    ("create_time_entries_bulk", "update_time_entry", "time_entry_id",
     {"description": "Révision"}),
    ("create_expenses_bulk", "update_expense", "expense_id",
     {"description": "Timbre (corrigé)"}),
])
def test_a_created_entry_hands_back_the_etag_its_next_edit_presents(
    monkeypatch, creator, editor, id_key, edit,
):
    db = _e2e_db(monkeypatch)
    dossier_id = _dossier_with_parties(db)
    row = {"dossier_id": dossier_id, "date": "2026-03-04",
           "description": "Premier jet"}
    row.update({"hours": 1.5} if creator == "create_time_entries_bulk"
               else {"amount_cents": 5000, "category": "timbre_judiciaire"})
    created = getattr(handlers, creator)({
        "entries": [row], "idempotency_key": f"cle-etag-{creator}"})
    entity = created["entities"][0]
    coll = "timeentries" if creator == "create_time_entries_bulk" else "expenses"
    assert entity["etag"] == db.peek(f"{coll}/{entity['id']}")["etag"]

    edited = getattr(handlers, editor)(
        {id_key: entity["id"], **edit, "expected_etag": entity["etag"]})
    assert edited["entity"]["etag"] == db.peek(f"{coll}/{entity['id']}")["etag"]


@pytest.mark.parametrize("recorder, args", [
    ("complete_dossier", {"sommaire": "Rempli par Claude."}),
    ("record_signification", {"partie_id": "p2", "date": "2026-07-15",
                              "mode": "huissier"}),
    ("record_prescription_event", {"type": "interruption_depot",
                                   "date": "2026-05-15"}),
])
def test_a_recorder_hands_back_the_dossier_etag_update_dossier_presents(
    monkeypatch, recorder, args,
):
    db = _e2e_db(monkeypatch)
    dossier_id = _dossier_with_parties(db)
    result = getattr(handlers, recorder)({"dossier_id": dossier_id, **args})
    stored = db.peek(f"dossiers/{dossier_id}")
    assert result["dossier_etag"] == stored["etag"]
    assert "etag" not in (result.get("entity") or {})

    edited = handlers.update_dossier({
        "dossier_id": dossier_id, "sommaire": "Deuxième version.",
        "expected_etag": result["dossier_etag"]})
    assert edited["entity"]["etag"] == db.peek(f"dossiers/{dossier_id}")["etag"]


def test_the_handed_back_etags_are_declared_and_never_required():
    """Returned etag fields are declared and optional (idempotency replays may omit them)."""
    from mcp.output_schemas import OUTPUT_SCHEMAS

    for tool in ("complete_dossier", "record_signification",
                 "record_prescription_event"):
        schema = OUTPUT_SCHEMAS[tool]
        assert schema["properties"]["dossier_etag"]["type"] == "string", tool
        assert "dossier_etag" not in schema.get("required", []), tool
        entity = schema["properties"].get("entity", {})
        assert "etag" not in entity.get("properties", {}), tool
    for tool in ("create_time_entries_bulk", "create_expenses_bulk"):
        entity = OUTPUT_SCHEMAS[tool]["properties"]["entities"]["items"]
        assert entity["properties"]["etag"]["type"] == "string", tool
        assert "etag" not in entity.get("required", []), tool
