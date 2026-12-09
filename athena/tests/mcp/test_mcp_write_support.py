"""Shared write protocol (run_write): idempotency claim/replay, commit tracking, and capability-strip hooks."""

import ast
import logging
import os
import pathlib
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from google.api_core import exceptions as gexc  # noqa: E402

with mock.patch("google.cloud.firestore.Client"):
    import mcp.handlers
    from mcp import tools
    from mcp import write_support as ws
    from mcp.tools import (
        DEFAULT_REFUSAL_REASON,
        CommittedWriteError,
        ToolArgumentError,
    )
    from models import provenance

from tests._fake_firestore import install  # noqa: E402

# Imported to register persistence hooks.
_ = (mcp.handlers,)

UTC = timezone.utc
ATHENA_DIR = pathlib.Path(__file__).resolve().parent.parent.parent
KEY = "cle-de-test-0001"
TASK_ID = "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"
DOSSIER_ID = "9d1c2b3a-4e5f-4a6b-8c7d-0e1f2a3b4c5d"


@pytest.fixture()
def fake(monkeypatch):
    """Shared fake store patched in as the idempotency store."""
    return install(monkeypatch, ws)


def _path(tool: str, key: str = KEY) -> str:
    return f"{ws.COLLECTION}/{ws._doc_id(tool, key)}"


def _entries(fake) -> dict:
    return fake.peek_collection(ws.COLLECTION)


def _note(n: int = 1) -> dict:
    return {"created": True, "note": {"id": f"n-{n}"}}


def _args(title: str = "T", key: str = KEY) -> dict:
    return {"idempotency_key": key, "title": title}


def _raising(exc: Exception):
    def execute():
        raise exc
    return execute


def _pending(fake, tool: str, args: dict, *, age: timedelta) -> None:
    """Seed a pending claim created *age* ago and never finalized."""
    now = datetime.now(UTC)
    fake.seed(_path(tool, args["idempotency_key"]), {
        "tool": tool,
        "args_fingerprint": ws.args_fingerprint(args),
        "status": "pending",
        "claim_id": str(uuid.uuid4()),
        "claimed_at": now - age,
        "created_at": now - age,
        "expire_at": now - age + ws.IDEMPOTENCY_TTL,
    })


def _fail_ops(fake, kinds: set, *, times: int = -1):
    """Fail commits touching mcp_idempotency with an op in *kinds*, forever or *times* times."""
    left = {"n": times}

    def hook(info):
        if left["n"] == 0:
            return
        if any(kind in kinds and path.startswith(ws.COLLECTION + "/")
               for kind, path in info.ops):
            left["n"] -= 1
            raise gexc.ServiceUnavailable("magasin indisponible")

    return fake.add_commit_hook(hook)


def _store_failures(caplog) -> list[dict]:
    return [
        r.json_fields for r in caplog.records
        if r.name == "pallas.mcp"
        and getattr(r, "json_fields", {}).get("event")
        == "mcp_idempotency_store_failure"
    ]


def _all_log_text(caplog) -> str:
    return "\n".join(
        f"{r.getMessage()} {getattr(r, 'json_fields', '')} {r.exc_text or ''}"
        for r in caplog.records
    )


def test_the_payload_no_longer_carries_a_dry_run_key(fake):
    """Callers reading legacy dry_run see its absence rather than a misleading False."""
    result = ws.run_write("create_note", _args(), _note)
    assert "dry_run" not in result
    assert result["idempotent_replay"] is False


def test_replay_returns_the_stored_result_without_rewriting(fake):
    calls = []

    def execute():
        calls.append("exécutée")
        return _note()

    first = ws.run_write("create_note", _args(), execute)
    assert first["idempotent_replay"] is False
    assert len(_entries(fake)) == 1

    second = ws.run_write("create_note", _args(), execute)
    assert calls == ["exécutée"]
    assert second["idempotent_replay"] is True
    assert second["note"]["id"] == "n-1"


def test_same_key_different_args_is_refused(fake):
    ws.run_write("create_note", _args("A"), _note)
    with pytest.raises(ToolArgumentError):
        ws.run_write("create_note", _args("B"),
                     lambda: pytest.fail("a conflict must not execute"))


def test_protocol_args_do_not_change_the_fingerprint():
    """Protocol keys (idempotency_key, legacy dry_run) are excluded from the argument fingerprint."""
    a = ws.args_fingerprint({"title": "T", "idempotency_key": "k",
                             "dry_run": True})
    b = ws.args_fingerprint({"title": "T", "idempotency_key": "autre"})
    assert a == b


def test_a_replay_round_trips_through_the_real_client(fake):
    payload = {"created": True, "ctag_bumped": True, "dav_synced": False,
               "note": {"id": "n-1", "dossier_id": "d-1", "warning": None}}
    first = ws.run_write("create_note", _args(), lambda: dict(payload))
    replay = ws.run_write("create_note", _args(),
                          lambda: pytest.fail("a replay must not execute"))
    assert first["idempotent_replay"] is False
    assert replay["idempotent_replay"] is True
    assert {k: v for k, v in replay.items() if k != "idempotent_replay"} == payload


def test_a_legacy_entry_without_a_status_replays_unchanged(fake):
    """Legacy entries stored before claims (without status) still replay unchanged."""
    now = datetime.now(UTC)
    fake.seed(_path("create_note"), {
        "tool": "create_note",
        "args_fingerprint": ws.args_fingerprint(_args()),
        "result": {"created": True, "note": {"id": "ancienne"},
                   "idempotent_replay": False},
        "created_at": now, "expire_at": now + ws.IDEMPOTENCY_TTL,
    })
    replay = ws.run_write("create_note", _args(),
                          lambda: pytest.fail("a legacy entry replays"))
    assert replay["idempotent_replay"] is True
    assert replay["note"]["id"] == "ancienne"


def test_the_key_is_claimed_before_execute_runs(fake):
    seen = {}

    def execute():
        seen.update(fake.peek(_path("create_note")) or {})
        return _note()

    ws.run_write("create_note", _args(), execute)
    assert seen["status"] == "pending"
    assert seen["args_fingerprint"] == ws.args_fingerprint(_args())
    assert seen["tool"] == "create_note"
    assert uuid.UUID(seen["claim_id"])
    assert seen["expire_at"] == seen["claimed_at"] + ws.IDEMPOTENCY_TTL
    assert "result" not in seen


def test_a_concurrent_same_key_call_is_refused_while_the_first_runs(fake):
    refused = {}

    def execute():
        with pytest.raises(ToolArgumentError) as excinfo:
            ws.run_write("create_note", _args(),
                         lambda: pytest.fail("the second call must not run"))
        refused["reason"] = excinfo.value.reason
        refused["message"] = str(excinfo.value)
        return _note()

    first = ws.run_write("create_note", _args(), execute)
    assert first["idempotent_replay"] is False
    assert refused["reason"] == "idempotency_in_flight"
    assert "MÊME clé" in refused["message"]
    assert "nouvelle clé" not in refused["message"].lower()
    again = ws.run_write("create_note", _args(),
                         lambda: pytest.fail("a finished call replays"))
    assert again["idempotent_replay"] is True


def test_a_young_pending_claim_is_refused_as_in_flight(fake):
    _pending(fake, "create_note", _args(), age=timedelta(minutes=2))
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(),
                     lambda: pytest.fail("an in-flight key must not run"))
    assert excinfo.value.reason == "idempotency_in_flight"
    assert "encore en cours" in str(excinfo.value)
    assert fake.peek(_path("create_note"))["status"] == "pending"


def test_a_stale_pending_claim_is_refused_as_interrupted(fake):
    """Pending claims older than the platform request deadline instruct re-read
    (new key only if nothing landed) and never auto-clear."""
    _pending(fake, "create_note", _args(),
             age=ws.IN_FLIGHT_WINDOW + timedelta(minutes=1))
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(),
                     lambda: pytest.fail("an interrupted key must not run"))
    assert excinfo.value.reason == "idempotency_interrupted"
    message = str(excinfo.value)
    assert "interrompu" in message and "relisez" in message
    assert "nouvelle clé seulement si rien n'a été écrit" in message
    assert "il ne peut plus être en cours" in message
    assert fake.peek(_path("create_note"))["status"] == "pending"


def test_a_pending_claim_with_other_arguments_is_a_conflict(fake):
    _pending(fake, "create_note", _args("A"), age=timedelta(minutes=1))
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args("B"),
                     lambda: pytest.fail("a conflict must not run"))
    assert excinfo.value.reason == "idempotency_conflict"


def test_a_claim_that_appears_between_the_read_and_the_create_wins(fake):
    """create() precondition makes claiming atomic: concurrent AlreadyExists triggers re-read."""
    args = _args()

    def racer(info):
        if ("create", _path("create_note")) in info.ops:
            remove()
            _pending(fake, "create_note", args, age=timedelta(seconds=1))

    remove = fake.add_commit_hook(racer)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", dict(args),
                     lambda: pytest.fail("the loser of the race must not run"))
    assert excinfo.value.reason == "idempotency_in_flight"


def test_a_claim_lost_on_every_attempt_is_refused_never_run_unclaimed(
    fake, monkeypatch, caplog
):
    """Repeated contention against active racers fails closed ('same key') under optional policy
    rather than executing unclaimed."""
    args = _args()
    path = _path("create_note")
    released = {"pending": False}

    def racer_claims(info):
        if ("create", path) in info.ops:
            _pending(fake, "create_note", args, age=timedelta(seconds=1))
            released["pending"] = True

    fake.add_commit_hook(racer_claims)
    server = fake._fake_server
    real_read = server.batch_get_documents

    def racer_releases(request, *a, **k):
        if released["pending"]:
            released["pending"] = False
            fake.external_delete(path)
        return real_read(request, *a, **k)

    monkeypatch.setattr(server, "batch_get_documents", racer_releases)

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        with pytest.raises(ToolArgumentError) as excinfo:
            ws.run_write("create_note", dict(args),
                         lambda: pytest.fail("never run while contended"))
    assert tools.idempotency_policy("create_note") == tools.IDEMPOTENCY_OPTIONAL
    assert excinfo.value.reason == "idempotency_in_flight"
    assert "MÊME clé" in str(excinfo.value)
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("claim", "ClaimContention")]


def test_the_in_flight_window_covers_the_platform_request_deadline():
    """In-flight window covers the max of gunicorn --timeout (60 s) and App Engine
    automatic-scaling deadline (10 min)."""
    yaml = (ATHENA_DIR / "app.yaml").read_text(encoding="utf-8")
    assert re.search(r"^automatic_scaling:", yaml, re.MULTILINE)
    assert not re.search(r"^(basic|manual)_scaling:", yaml, re.MULTILINE)
    gunicorn = re.search(r"--timeout (\d+)", yaml)
    assert gunicorn
    assert timedelta(seconds=int(gunicorn.group(1))) <= ws.PLATFORM_REQUEST_DEADLINE
    assert ws.PLATFORM_REQUEST_DEADLINE == timedelta(minutes=10)
    assert ws.IN_FLIGHT_WINDOW > ws.PLATFORM_REQUEST_DEADLINE


def _age_entry(fake, tool: str = "create_note") -> None:
    entry = fake.peek(_path(tool))
    entry["expire_at"] = datetime.now(UTC) - timedelta(minutes=1)
    fake.external_write(_path(tool), entry)


def test_expired_record_reads_as_a_first_write(fake):
    execute_calls = []

    def execute():
        execute_calls.append("exécutée")
        return _note(len(execute_calls))

    ws.run_write("create_note", _args(), execute)
    _age_entry(fake)

    again = ws.run_write("create_note", _args(), execute)
    assert again["idempotent_replay"] is False
    assert len(execute_calls) == 2
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "committed"
    assert entry["result"]["note"]["id"] == "n-2"
    assert entry["expire_at"] > datetime.now(UTC)


def test_an_expired_entry_is_deleted_only_as_it_was_read(fake):
    """Expired claim deletion uses last_update_time precondition so newer claims are never deleted."""
    ws.run_write("create_note", _args(), _note)
    _age_entry(fake)
    args = _args()

    def racer(info):
        if ("delete", _path("create_note")) in info.ops:
            remove()
            _pending(fake, "create_note", args, age=timedelta(seconds=1))

    remove = fake.add_commit_hook(racer)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", dict(args),
                     lambda: pytest.fail("the other call holds the key"))
    assert excinfo.value.reason == "idempotency_in_flight"
    assert fake.peek(_path("create_note"))["status"] == "pending"


def _commit_then(exc: Exception, *, collection="tasks", doc_id=TASK_ID):
    def execute():
        provenance.note_commit(collection, doc_id)
        raise exc
    return execute


def _unexpected(caplog) -> list:
    return [r for r in caplog.records if r.name == "pallas.unexpected"]


def test_a_failure_after_the_commit_is_reported_committed_never_retryable(
    fake, caplog
):
    """Failures after provenance.note_commit surface as CommittedWriteError (non-retryable)."""
    with caplog.at_level(logging.INFO):
        with pytest.raises(CommittedWriteError) as excinfo:
            ws.run_write("create_task",
                         {"idempotency_key": KEY, "dossier_id": DOSSIER_ID},
                         _commit_then(RuntimeError("bump exploded")))
    error = excinfo.value
    assert (error.tool, error.entity_id, error.dossier_id) == (
        "create_task", TASK_ID, DOSSIER_ID)
    assert error.collection == "tasks" and error.rows == 1
    assert error.replay is False
    message = str(error)
    assert "ENREGISTRÉE" in message and "NE PAS RÉESSAYER" in message
    assert "relisez l'élément" in message
    assert "même idempotency_key" in message and "sans clé" in message
    assert TASK_ID in message
    assert isinstance(error.__cause__, RuntimeError)
    assert not isinstance(error, ToolArgumentError)

    entry = fake.peek(_path("create_task"))
    assert entry["status"] == "partial"
    assert (entry["entity_id"], entry["dossier_id"], entry["collection"],
            entry["rows"]) == (TASK_ID, DOSSIER_ID, "tasks", 1)
    assert entry["commits"] == [{"collection": "tasks", "id": TASK_ID}]
    assert "result" not in entry
    (line,) = _unexpected(caplog)
    assert line.levelno == logging.ERROR
    assert line.json_fields["tool"] == "create_task"
    assert line.json_fields["commits"] == 1
    assert line.exc_info or line.exc_text


def test_a_same_key_retry_after_a_partial_re_raises_without_executing(fake):
    args = {"idempotency_key": KEY, "dossier_id": DOSSIER_ID}
    with pytest.raises(CommittedWriteError):
        ws.run_write("create_task", dict(args),
                     _commit_then(RuntimeError("boom")))
    with pytest.raises(CommittedWriteError) as excinfo:
        ws.run_write("create_task", dict(args),
                     lambda: pytest.fail("a partial write must not re-run"))
    assert excinfo.value.replay is True
    assert excinfo.value.entity_id == TASK_ID
    assert excinfo.value.dossier_id == DOSSIER_ID
    assert "NE PAS RÉESSAYER" in str(excinfo.value)


def test_a_refusal_after_the_commit_is_a_handler_bug_reported_committed(
    fake, caplog
):
    """A ToolArgumentError raised after commit still reports committed and logs without traceback."""
    with caplog.at_level(logging.INFO):
        with pytest.raises(CommittedWriteError):
            ws.run_write("create_task", {"idempotency_key": KEY},
                         _commit_then(ToolArgumentError("titre SECRET")))
    assert fake.peek(_path("create_task"))["status"] == "partial"
    (line,) = _unexpected(caplog)
    assert not line.exc_info and not line.exc_text
    assert line.json_fields["error_type"] == "ToolArgumentError"
    assert "SECRET" not in _all_log_text(caplog)


def test_a_bulk_partial_counts_its_distinct_rows(fake):
    def execute():
        provenance.note_commit("timeentries", TASK_ID)
        provenance.note_commit("timeentries", DOSSIER_ID)
        provenance.note_commit("timeentries", TASK_ID)
        raise RuntimeError("row 3 exploded")

    with pytest.raises(CommittedWriteError) as excinfo:
        ws.run_write("set_time_entry_phase_bulk", {"idempotency_key": KEY},
                     execute)
    assert excinfo.value.rows == 2
    assert "2 éléments écrits" in str(excinfo.value)
    entry = fake.peek(_path("set_time_entry_phase_bulk"))
    assert entry["rows"] == 2 and len(entry["commits"]) == 2


def test_a_dossier_recorder_names_the_committed_dossier(fake):
    with pytest.raises(CommittedWriteError) as excinfo:
        ws.run_write("record_signification", {"idempotency_key": KEY},
                     _commit_then(RuntimeError("x"), collection="dossiers",
                                  doc_id=DOSSIER_ID))
    assert excinfo.value.dossier_id == DOSSIER_ID


def test_a_non_id_dossier_argument_never_reaches_the_record(fake):
    """Only UUID-shaped dossier_id values reach idempotency records and logs."""
    with pytest.raises(CommittedWriteError) as excinfo:
        ws.run_write("create_task",
                     {"idempotency_key": KEY, "dossier_id": "Tremblay c. Lavoie"},
                     _commit_then(RuntimeError("x")))
    assert excinfo.value.dossier_id is None
    assert fake.peek(_path("create_task"))["dossier_id"] == ""
    assert "Tremblay" not in str(excinfo.value)


def test_a_post_commit_failure_without_a_key_still_says_committed():
    """Post-commit failure without an idempotency key still instructs callers not to retry."""
    with pytest.raises(CommittedWriteError):
        ws.run_write("create_task", {}, _commit_then(RuntimeError("x")))


def test_the_provenance_context_is_reset_after_a_committed_failure(fake):
    with pytest.raises(CommittedWriteError):
        ws.run_write("create_task", {"idempotency_key": KEY},
                     _commit_then(RuntimeError("x")))
    assert provenance.current_via() == "script"
    assert provenance.current_tool() == ""
    assert provenance.committed_writes() == ()


def test_the_real_model_s_own_commit_note_drives_it_end_to_end(monkeypatch):
    """Real model's provenance.note_commit drives CommittedWriteError end-to-end."""
    import dav.sync as dav_sync
    import mcp.handlers as handlers
    from models import note as note_model

    fake = install(monkeypatch, note_model, dav_sync, ws)

    def broken_builder(*_a, **_k):
        raise RuntimeError("builder exploded")

    monkeypatch.setattr(handlers, "_write_result", broken_builder)
    args = {"title": "Recherche", "content": "Texte.", "idempotency_key": KEY}
    with pytest.raises(CommittedWriteError) as excinfo:
        handlers.create_note(dict(args))

    (note_id,) = fake.peek_collection("notes")
    assert excinfo.value.entity_id == note_id
    assert excinfo.value.collection == "notes"
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "partial" and entry["entity_id"] == note_id

    with pytest.raises(CommittedWriteError) as again:
        handlers.create_note(dict(args))
    assert again.value.replay is True
    assert list(fake.peek_collection("notes")) == [note_id]


def test_a_write_that_commits_and_succeeds_is_simply_committed(fake):
    def execute():
        provenance.note_commit("tasks", TASK_ID)
        return {"created": True, "entity": {"id": TASK_ID}}

    result = ws.run_write("create_task", {"idempotency_key": KEY}, execute)
    assert result["idempotent_replay"] is False
    assert fake.peek(_path("create_task"))["status"] == "committed"


def test_refused_write_records_nothing(fake):
    with pytest.raises(ToolArgumentError):
        ws.run_write("create_note", _args(), _raising(ToolArgumentError("refusé")))
    assert _entries(fake) == {}


def test_a_refused_call_releases_its_claim_so_a_corrected_retry_runs(fake):
    calls = []

    def refuse():
        calls.append("refusée")
        raise ToolArgumentError("titre manquant")

    with pytest.raises(ToolArgumentError):
        ws.run_write("create_note", _args(), refuse)
    assert _entries(fake) == {}

    def accept():
        calls.append("acceptée")
        return _note()

    result = ws.run_write("create_note", _args(), accept)
    assert calls == ["refusée", "acceptée"]
    assert result["idempotent_replay"] is False


def test_a_release_deletes_only_the_claim_this_call_made(fake, caplog):
    """Claim release deletes under the claim's own last_update_time precondition."""
    def execute():
        entry = fake.peek(_path("create_note"))
        fake.external_write(_path("create_note"), {**entry, "claim_id": "autre"})
        raise ToolArgumentError("refusé")

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        with pytest.raises(ToolArgumentError):
            ws.run_write("create_note", _args(), execute)
    assert fake.peek(_path("create_note"))["claim_id"] == "autre"
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("release", "FailedPrecondition")]


def test_an_optional_tool_releases_its_claim_on_a_pre_commit_failure(fake):
    with pytest.raises(RuntimeError):
        ws.run_write("create_note", _args(), _raising(RuntimeError("firestore")))
    assert _entries(fake) == {}
    assert ws.run_write("create_note", _args(), _note)["idempotent_replay"] is False


def test_finalize_is_partial_and_keeps_the_claim_identity(fake):
    """finalize uses partial update so claim fingerprint and identity survive for replay."""
    claims = []

    def execute():
        claims.append(fake.peek(_path("create_note")))
        return _note()

    ws.run_write("create_note", _args(), execute)
    (claim,) = claims
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "committed"
    for key in ("tool", "args_fingerprint", "claim_id", "claimed_at",
                "created_at", "expire_at"):
        assert entry[key] == claim[key], key
    assert entry["result"]["note"]["id"] == "n-1"
    assert entry["result"]["idempotent_replay"] is False
    assert ws.run_write("create_note", _args(), _note)["idempotent_replay"] is True


def test_a_finalize_failure_leaves_the_claim_pending_and_never_duplicates(
    fake, caplog
):
    """Finalize failure leaves the claim pending so same-key retries fail as in-flight rather than duplicating."""
    remove = _fail_ops(fake, {"update"})
    calls = []

    def execute():
        calls.append("écrit")
        return _note(len(calls))

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        first = ws.run_write("create_note", _args(), execute)
    assert first["idempotent_replay"] is False
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("finalize", "ServiceUnavailable")]
    assert fake.peek(_path("create_note"))["status"] == "pending"

    remove()
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(), execute)
    assert excinfo.value.reason == "idempotency_in_flight"
    assert calls == ["écrit"]
    message = str(excinfo.value)
    assert "sans que son résultat ait pu être enregistré" in message
    assert "si son résultat a été enregistré" in message


@pytest.fixture()
def required(monkeypatch):
    monkeypatch.setitem(tools.TOOLS["create_note"], "idempotency",
                        tools.IDEMPOTENCY_REQUIRED)


def test_the_policy_is_the_registry_declaration():
    for name in tools.WRITE_TOOLS:
        assert tools.idempotency_policy(name) == tools.TOOLS[name]["idempotency"]


def test_an_unrecognised_policy_reads_as_required(monkeypatch):
    monkeypatch.setitem(tools.TOOLS["create_note"], "idempotency", "optionnel")
    assert tools.idempotency_policy("create_note") == tools.IDEMPOTENCY_REQUIRED


def test_a_required_tool_refuses_a_call_without_a_key(fake, required):
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", {"title": "T"},
                     lambda: pytest.fail("a keyless call must not run"))
    assert excinfo.value.reason == "idempotency_required"
    assert _entries(fake) == {}


def test_a_required_tool_fails_closed_when_the_store_is_down(
    monkeypatch, required, caplog
):
    broken = mock.Mock()
    broken.collection.side_effect = RuntimeError("firestore down")
    monkeypatch.setattr(ws, "db", broken)
    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        with pytest.raises(ToolArgumentError) as excinfo:
            ws.run_write("create_note", _args(),
                         lambda: pytest.fail("nothing runs unclaimed"))
    assert excinfo.value.reason == "idempotency_store_unavailable"
    assert "rien n'a été écrit" in str(excinfo.value)
    assert [f["op"] for f in _store_failures(caplog)] == ["lookup"]


def test_a_required_tool_fails_closed_when_the_claim_cannot_be_created(
    fake, required
):
    _fail_ops(fake, {"create"})
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(),
                     lambda: pytest.fail("nothing runs unclaimed"))
    assert excinfo.value.reason == "idempotency_store_unavailable"
    assert _entries(fake) == {}


def test_a_required_tool_keeps_its_claim_on_a_pre_commit_failure(fake, required):
    """Required-policy tools keep the claim pending on pre-commit exceptions to force re-read."""
    with pytest.raises(RuntimeError):
        ws.run_write("create_note", _args(), _raising(RuntimeError("timeout")))
    assert fake.peek(_path("create_note"))["status"] == "pending"
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(), _note)
    assert excinfo.value.reason == "idempotency_in_flight"


def test_a_required_tool_still_releases_on_a_refusal(fake, required):
    with pytest.raises(ToolArgumentError):
        ws.run_write("create_note", _args(), _raising(ToolArgumentError("non")))
    assert _entries(fake) == {}


@pytest.mark.parametrize("policy", [tools.IDEMPOTENCY_OPTIONAL,
                                    tools.IDEMPOTENCY_REQUIRED])
def test_an_uncertain_outcome_keeps_its_claim_under_either_policy(
    fake, monkeypatch, policy,
):
    """Refusals with keep_claim=True retain the claim under both optional and required policies."""
    monkeypatch.setitem(tools.TOOLS["create_note"], "idempotency", policy)
    uncertain = ToolArgumentError("issue incertaine",
                                  reason="invoice_outcome_uncertain",
                                  keep_claim=True)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(), _raising(uncertain))
    assert excinfo.value is uncertain
    assert fake.peek(_path("create_note"))["status"] == "pending"
    with pytest.raises(ToolArgumentError) as retried:
        ws.run_write("create_note", _args(),
                     lambda: pytest.fail("a same-key retry must not run"))
    assert retried.value.reason == "idempotency_in_flight"


def test_keep_claim_defaults_to_false():
    assert ToolArgumentError("non").keep_claim is False
    assert ToolArgumentError("non", keep_claim=True).keep_claim is True


def test_store_fails_open_both_ways(monkeypatch):
    broken = mock.Mock()
    broken.collection.side_effect = RuntimeError("firestore down")
    monkeypatch.setattr(ws, "db", broken)

    result = ws.run_write(
        "create_note", {"idempotency_key": "cle-quand-meme", "title": "T"},
        lambda: {"created": True, "note": {"id": "n-1"}},
    )
    assert result["idempotent_replay"] is False
    assert result["note"]["id"] == "n-1"


def test_an_unclaimed_call_still_stores_its_result_for_a_later_replay(
    fake, caplog
):
    """When claim create() fails open, best-effort post-commit create still enables later replay."""
    _fail_ops(fake, {"create"}, times=1)
    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        first = ws.run_write("create_note", _args(), _note)
    assert first["idempotent_replay"] is False
    assert [f["op"] for f in _store_failures(caplog)] == ["claim"]
    assert fake.peek(_path("create_note"))["status"] == "committed"
    replay = ws.run_write("create_note", _args(),
                          lambda: pytest.fail("the stored result replays"))
    assert replay["idempotent_replay"] is True


def test_an_unclaimed_partial_is_still_recorded(fake):
    _fail_ops(fake, {"create"}, times=1)
    with pytest.raises(CommittedWriteError):
        ws.run_write("create_task", {"idempotency_key": KEY},
                     _commit_then(RuntimeError("x")))
    assert fake.peek(_path("create_task"))["status"] == "partial"
    with pytest.raises(CommittedWriteError) as excinfo:
        ws.run_write("create_task", {"idempotency_key": KEY},
                     lambda: pytest.fail("must not re-run"))
    assert excinfo.value.replay is True


def _mock_snapshot_db():
    """MagicMock snapshots (truthy exists/to_dict) fail closed rather than acting like valid entries."""
    db = mock.MagicMock()
    db.collection.return_value.document.return_value.get.return_value = (
        mock.MagicMock())
    return db


def test_a_non_dict_snapshot_is_unreadable_never_a_replay(monkeypatch, caplog):
    monkeypatch.setattr(ws, "db", _mock_snapshot_db())
    calls = []

    def execute():
        calls.append("x")
        return _note()

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write("create_note", _args(), execute)
    assert calls == ["x"]
    assert result["idempotent_replay"] is False
    (failure,) = [f for f in _store_failures(caplog) if f["op"] == "lookup"]
    assert failure["error_type"] == "MalformedEntry"


def test_a_non_dict_snapshot_refuses_a_required_tool(monkeypatch, required):
    monkeypatch.setattr(ws, "db", _mock_snapshot_db())
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(), lambda: pytest.fail("no"))
    assert excinfo.value.reason == "idempotency_store_unavailable"


def test_an_unknown_status_is_unreadable(fake, caplog):
    now = datetime.now(UTC)
    fake.seed(_path("create_note"), {
        "tool": "create_note", "args_fingerprint": ws.args_fingerprint(_args()),
        "status": "étrange", "created_at": now,
        "expire_at": now + ws.IDEMPOTENCY_TTL,
    })
    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        ws.run_write("create_note", _args(), _note)
    ops = [(f["op"], f["error_type"]) for f in _store_failures(caplog)]
    assert ("lookup", "MalformedEntry") in ops


def test_a_refusal_defaults_to_the_generic_reason_and_keeps_its_message():
    exc = ToolArgumentError("Le dossier est introuvable.")
    assert str(exc) == "Le dossier est introuvable."
    assert exc.reason == DEFAULT_REFUSAL_REASON == "argument_refused"
    named = ToolArgumentError("Refusé.", reason="idempotency_conflict")
    assert str(named) == "Refusé." and named.reason == "idempotency_conflict"
    pytest.raises(TypeError, ToolArgumentError, "Refusé.",
                  "idempotency_conflict")


def test_tool_argument_error_client_message_ignores_str_override(monkeypatch):
    """Endpoint emits client_message rather than str(exc) to prevent message/traceback leaks."""
    from mcp import endpoint

    class _Rendered(ToolArgumentError):
        def __str__(self) -> str:
            return "Traceback (most recent call last): SECRET"

    err = _Rendered("Paramètre invalide.")
    assert err.client_message == "Paramètre invalide."

    def _raise_rendered(_args):
        raise _Rendered("Paramètre invalide.")

    monkeypatch.setattr(endpoint, "granted_scopes", lambda: {"athena:read"})
    monkeypatch.setattr(mcp.handlers, "list_dossiers", _raise_rendered)
    result = endpoint._tools_call(
        {"name": "list_dossiers", "arguments": {}}, "2025-03-26"
    )
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert text == "Paramètre invalide."
    assert "SECRET" not in text and "Traceback" not in text


def test_a_key_conflict_is_refused_under_its_own_reason(fake):
    ws.run_write("create_note", _args("A"), _note)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args("B"), _note)
    assert excinfo.value.reason == "idempotency_conflict"


def test_both_store_failures_are_typed_events_naming_the_operation(
    monkeypatch, caplog
):
    """Optional-policy store failures emit typed mcp_idempotency_store_failure events without exception text."""
    broken = mock.Mock()
    broken.collection.side_effect = RuntimeError("résultat SECRET du client")
    monkeypatch.setattr(ws, "db", broken)

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write(
            "create_note", {"idempotency_key": "cle-quand-meme", "title": "T"},
            lambda: {"created": True, "note": {"id": "n-1"}},
        )

    assert result["note"]["id"] == "n-1"
    failures = _store_failures(caplog)
    assert [f["op"] for f in failures] == ["lookup", "record"]
    for fields in failures:
        assert fields["tool"] == "create_note"
        assert fields["outcome"] == "failure"
        assert fields["error_type"] == "RuntimeError"
    assert all(
        r.levelno == logging.WARNING for r in caplog.records
        if r.name == "pallas.mcp"
    )
    assert "SECRET" not in _all_log_text(caplog)


def test_a_store_that_refuses_every_write_degrades_to_an_uncovered_retry(
    fake, caplog
):
    """When all idempotency store writes fail, optional-policy writes run unclaimed and emit both failure events."""
    remove = _fail_ops(fake, {"create", "update", "delete", "set"})
    calls = []

    def execute():
        calls.append("écrit")
        return _note(len(calls))

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        first = ws.run_write("create_note", _args(), execute)
    assert first["idempotent_replay"] is False
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("claim", "ServiceUnavailable"), ("record", "ServiceUnavailable"),
    ]
    assert _entries(fake) == {}

    remove()
    second = ws.run_write("create_note", _args(), execute)
    assert calls == ["écrit", "écrit"]
    assert second["idempotent_replay"] is False


def test_write_support_logs_through_the_typed_helpers_only():
    """write_support logs exclusively through typed observability helpers."""
    source = pathlib.Path(ws.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    assert "logging" not in imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "logger" not in names
    assert {"log_mcp_event", "log_unexpected"} <= names


def test_the_commit_record_is_read_inside_the_writing_block():
    """committed_writes() is cleared on writing_via exit, so it must be read inside the block."""
    tree = ast.parse(pathlib.Path(ws.__file__).read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "run_write")
    reads = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "committed_writes"]
    assert reads
    blocks = [w for w in ast.walk(fn) if isinstance(w, ast.With) and any(
        isinstance(i.context_expr, ast.Call)
        and getattr(i.context_expr.func, "attr", "") == "writing_via"
        for i in w.items)]
    inside = {id(n) for w in blocks for n in ast.walk(w)}
    assert all(id(r) in inside for r in reads)

SESSION_URL = ("https://storage.googleapis.com/upload/storage/v1/b/bkt/o"
               "?uploadType=resumable&name=staging%2Fu%2Fmcp%2Ft%2Fupload.pdf"
               "&upload_id=ADPycdt-secret-session")
TICKET_ID = "5e8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"


def _ticket_payload(url: str = SESSION_URL) -> dict:
    return {"ticket_id": TICKET_ID, "upload_url": url, "method": "PUT",
            "headers": {"Content-Type": "application/pdf",
                        "Content-Length": "123"},
            "entity": {"id": TICKET_ID, "dossier_id": DOSSIER_ID}}


def _strip(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in ("upload_url", "headers")}


def _same(stored: dict) -> dict:
    return stored


def _raise_key_error(_payload: dict) -> dict:
    raise KeyError("upload_url")


@pytest.fixture()
def hooks(monkeypatch):
    monkeypatch.setattr(ws, "_PERSISTENCE_HOOKS", dict(ws._PERSISTENCE_HOOKS))
    return ws._PERSISTENCE_HOOKS


def _stored_texts(fake) -> list[str]:
    return [repr(entry) for entry in _entries(fake).values()]


def test_capability_detection_by_name_and_by_marker():
    for payload in ({"upload_url": "x"}, {"a": {"signed_url": "x"}},
                    {"a": [{"storage_path": "users/u/x"}]}, {"url": "x"},
                    {"preview_url": "x"}, {"a": ("x", SESSION_URL)},
                    {"note": "…?X-Goog-Signature=abc"},
                    {"note": "…&x-goog-credential=abc"}):
        assert ws.capability_in(payload), payload
    for payload in ({"conference_uri": "https://meet.example/x"},
                    {"folder_path": "Projets"}, {"urls_count": 2},
                    {"note": "https://canlii.ca/t/abc"}, {}, [], "texte", 3):
        assert not ws.capability_in(payload), payload


def test_a_capability_in_another_case_or_a_v2_signature_is_caught():
    """Capability-stripping guard checks keys case-insensitively and catches V2 as well as V4 signed URLs."""
    v2 = ("https://storage.googleapis.com/b/o?GoogleAccessId=sa%40p.iam."
          "gserviceaccount.com&Expires=1&Signature=abc")
    for payload in ({"Upload_URL": "x"}, {"a": {"SIGNED_URL": "x"}},
                    {"Storage_Path": "users/u/x"}, {"URL": "x"},
                    {"lien": v2}):
        assert ws.capability_in(payload), payload
    assert ws.is_capability_key("Download_Url")
    assert not ws.is_capability_key("Conference_URI")


def test_persist_stores_its_copy_and_the_caller_keeps_the_url(fake, hooks):
    seen = []

    def persist(payload):
        seen.append(dict(payload))
        payload["mutated_by_persist"] = True
        payload["entity"]["mutated"] = True
        return _strip(payload)

    ws.register_persistence_hooks("create_note", persist=persist,
                                  rehydrate=_same)
    result = ws.run_write("create_note", _args(), _ticket_payload)
    assert result["upload_url"] == SESSION_URL
    assert "mutated_by_persist" not in result
    assert "mutated" not in result["entity"]
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "committed"
    assert entry["result"]["ticket_id"] == TICKET_ID
    assert "upload_url" not in entry["result"]
    assert "headers" not in entry["result"]
    assert not any("upload_id" in t for t in _stored_texts(fake))
    assert seen and seen[0]["upload_url"] == SESSION_URL


def test_a_replay_is_rehydrated_before_the_replay_flag(fake, hooks):
    reopened = []

    def rehydrate(stored):
        reopened.append(dict(stored))
        return {**stored, "upload_url": SESSION_URL.replace("secret", "fresh"),
                "headers": {"Content-Type": "application/pdf"}}

    ws.register_persistence_hooks("create_note", persist=_strip,
                                  rehydrate=rehydrate)
    ws.run_write("create_note", _args(), _ticket_payload)
    replay = ws.run_write("create_note", _args(),
                          lambda: pytest.fail("a replay must not execute"))
    assert replay["idempotent_replay"] is True
    assert replay["upload_url"].endswith("fresh-session")
    assert replay["ticket_id"] == TICKET_ID
    assert "upload_url" not in reopened[0]
    assert reopened[0]["idempotent_replay"] is False
    assert not any("upload_id" in t for t in _stored_texts(fake))


def test_a_rehydrate_refusal_refuses_the_replay_and_writes_nothing(fake, hooks):
    def closed(_stored):
        raise ToolArgumentError("Ce ticket de téléversement est fermé : "
                                "ouvrez-en un nouveau.")

    ws.register_persistence_hooks("create_note", persist=_strip,
                                  rehydrate=closed)
    ws.run_write("create_note", _args(), _ticket_payload)
    before = _entries(fake)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(),
                     lambda: pytest.fail("a replay must not execute"))
    assert "fermé" in str(excinfo.value)
    assert _entries(fake) == before


def test_a_rehydrate_that_returns_a_non_dict_fails_loudly(fake, hooks):
    ws.register_persistence_hooks("create_note", persist=_strip,
                                  rehydrate=lambda stored: None)
    ws.run_write("create_note", _args(), _ticket_payload)
    with pytest.raises(TypeError):
        ws.run_write("create_note", _args(), lambda: pytest.fail("no"))


def test_a_forgotten_hook_never_persists_a_capability(fake, hooks, caplog):
    """Capability-bearing results without persist hooks refuse to store and leave the claim pending."""
    calls = []

    def execute():
        calls.append("écrit")
        return _ticket_payload()

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write("create_note", _args(), execute)
    assert result["upload_url"] == SESSION_URL
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "pending" and "result" not in entry
    failures = _store_failures(caplog)
    assert [(f["op"], f["error_type"]) for f in failures] == [
        ("finalize", "CapabilityInResult")]
    assert "upload_id" not in _all_log_text(caplog)
    with pytest.raises(ToolArgumentError) as excinfo:
        ws.run_write("create_note", _args(), execute)
    assert excinfo.value.reason == "idempotency_in_flight"
    assert calls == ["écrit"]


def test_a_signed_url_in_a_string_value_is_never_persisted(fake, hooks):
    payload = {"created": True, "note": {
        "id": "n-1", "lien": "https://storage.googleapis.com/b/o"
                            "?X-Goog-Algorithm=GOOG4&X-Goog-Signature=deadbeef"}}
    ws.run_write("create_note", _args(), lambda: dict(payload))
    assert "result" not in fake.peek(_path("create_note"))


def test_an_unclaimed_call_never_records_a_capability_either(fake, hooks, caplog):
    _fail_ops(fake, {"create"}, times=1)
    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write("create_note", _args(), _ticket_payload)
    assert result["upload_url"] == SESSION_URL
    assert _entries(fake) == {}
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("claim", "ServiceUnavailable"), ("record", "CapabilityInResult")]


@pytest.mark.parametrize("persist, error_type", [
    (_raise_key_error, "KeyError"),
    (lambda p: None, "TypeError"),
    (lambda p: p, "CapabilityInResult"),
])
def test_a_failing_persist_stores_nothing_and_says_so(fake, hooks, caplog,
                                                      persist, error_type):
    ws.register_persistence_hooks("create_note", persist=persist,
                                  rehydrate=_same)
    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write("create_note", _args(), _ticket_payload)
    assert result["upload_url"] == SESSION_URL
    entry = fake.peek(_path("create_note"))
    assert entry["status"] == "pending" and "result" not in entry
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("finalize", error_type)]


def test_registration_is_guarded(hooks):
    with pytest.raises(KeyError):
        ws.register_persistence_hooks("no_such_tool", persist=_strip,
                                      rehydrate=_same)
    read_tool = next(t for t in tools.TOOLS if t not in tools.WRITE_TOOLS)
    with pytest.raises(ValueError):
        ws.register_persistence_hooks(read_tool, persist=_strip,
                                      rehydrate=_same)
    with pytest.raises(TypeError):
        ws.register_persistence_hooks("create_note", persist=_strip,
                                      rehydrate=None)
    ws.register_persistence_hooks("create_note", persist=_strip,
                                  rehydrate=_same)
    ws.register_persistence_hooks("create_note", persist=_strip,
                                  rehydrate=_same)
    with pytest.raises(ValueError):
        ws.register_persistence_hooks("create_note", persist=_same,
                                      rehydrate=_same)
    assert ws.persistence_hooks("create_note").persist is _strip
    assert "create_note" in ws.persistence_tools()
    assert ws.persistence_hooks("create_task") is None


def test_every_tool_declaring_persist_never_stores_an_upload_url(fake, hooks):
    """Every tool declaring persist hooks keeps upload_url out of mcp_idempotency."""
    declared = set(ws.persistence_tools())
    scratch = "create_task" if "create_task" not in declared else "create_note"
    ws.register_persistence_hooks(scratch, persist=_strip, rehydrate=_same)
    for n, tool in enumerate(sorted(declared | {scratch})):
        key = f"cle-derivee-{n:04d}"
        ws.run_write(tool, {"idempotency_key": key}, _ticket_payload)
        entry = fake.peek(_path(tool, key)) or {}
        assert "upload_url" not in repr(entry), tool
        assert not ws.capability_in(entry), tool
    assert not any("upload_id" in t for t in _stored_texts(fake))


def _incomplete(calls: list):
    def execute():
        calls.append("exécutée")
        return {"updated": True, "entity": {"id": DOSSIER_ID},
                ws.NO_REPLAY_KEY: True}
    return execute


def test_a_no_replay_result_is_never_stored_and_the_retry_runs_again(fake):
    calls: list = []
    first = ws.run_write("create_note", _args(), _incomplete(calls))
    assert ws.NO_REPLAY_KEY not in first
    assert first["idempotent_replay"] is False
    assert _entries(fake) == {}

    second = ws.run_write("create_note", _args(), _incomplete(calls))
    assert calls == ["exécutée", "exécutée"]
    assert second["idempotent_replay"] is False
    assert _entries(fake) == {}


def test_a_complete_result_after_an_incomplete_one_is_recorded_and_replayed(fake):
    calls: list = []
    ws.run_write("create_note", _args(), _incomplete(calls))

    def complete():
        calls.append("complète")
        return {"updated": True, "entity": {"id": DOSSIER_ID}}

    ws.run_write("create_note", _args(), complete)
    assert fake.peek(_path("create_note"))["status"] == "committed"
    third = ws.run_write("create_note", _args(), complete)
    assert third["idempotent_replay"] is True
    assert calls == ["exécutée", "complète"]


def test_a_false_marker_is_popped_and_the_result_recorded(fake):
    result = ws.run_write("create_note", _args(), lambda: {
        "created": True, "note": {"id": "n-1"}, ws.NO_REPLAY_KEY: False})
    assert ws.NO_REPLAY_KEY not in result
    stored = fake.peek(_path("create_note"))
    assert stored["status"] == "committed"
    assert ws.NO_REPLAY_KEY not in stored["result"]


def test_a_no_replay_result_without_a_key_is_simply_returned(fake):
    result = ws.run_write("create_note", {"title": "T"}, _incomplete([]))
    assert ws.NO_REPLAY_KEY not in result
    assert _entries(fake) == {}


def test_a_no_replay_release_that_fails_is_logged_never_raised(fake, caplog):
    """Failed release on _no_replay logs without raising so committed writes still return success."""
    def execute():
        entry = fake.peek(_path("create_note"))
        fake.external_write(_path("create_note"), {**entry, "claim_id": "autre"})
        return {"updated": True, ws.NO_REPLAY_KEY: True}

    with caplog.at_level(logging.WARNING, logger="pallas.mcp"):
        result = ws.run_write("create_note", _args(), execute)
    assert result["updated"] is True and ws.NO_REPLAY_KEY not in result
    assert fake.peek(_path("create_note"))["claim_id"] == "autre"
    assert [(f["op"], f["error_type"]) for f in _store_failures(caplog)] == [
        ("release", "FailedPrecondition")]
