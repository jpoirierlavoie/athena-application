"""Tests for the MCP JSON-RPC endpoint (transport rules + dispatch)."""

import ast
import json
import logging
import os
import pathlib
import re
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# config.py resolves env vars at import time — set the minimum before any
# app module import.
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

from flask import Flask

# models/__init__.py instantiates the Firestore client at import time —
# patch the constructor so no credentials are required (same pattern as
# test_dashboard_aggregation.py pattern.
with mock.patch("google.cloud.firestore.Client"):
    import mcp as mcp_pkg
    import mcp.bearer as bearer
    import mcp.disclosure as disclosure
    import mcp.endpoint as endpoint
    import mcp.handlers as handlers
    import mcp.store as store
    import mcp.tools as tools
    import mcp.write_support as write_support

from tests._fake_firestore import install as install_fake  # noqa: E402

UTC = timezone.utc
ATHENA_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AUTH = {"Authorization": "Bearer test-token"}


def _make_app(**config) -> Flask:
    app = Flask(__name__, template_folder=os.path.join(ATHENA_DIR, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["MCP_CANONICAL_ORIGIN"] = "https://athena.poirierlavoie.ca"
    app.config["ENV"] = "development"
    app.config["RATELIMIT_ENABLED"] = False
    app.config.update(config)

    from security import csrf, limiter

    csrf.init_app(app)
    limiter.init_app(app)
    mcp_pkg.register_mcp(app)
    csrf.exempt(mcp_pkg.mcp_bp)
    return app


@pytest.fixture()
def client(monkeypatch):
    bearer.reset_brake_state()
    valid_doc = {
        "token_type": "access",
        "client_id": "client-1",
        "scope": "athena:read",
        "resource": None,
        "family_id": "fam-1",
        "revoked": False,
        "expire_at": datetime.now(UTC) + timedelta(hours=1),
    }
    monkeypatch.setattr(store, "get_token", lambda h: dict(valid_doc))
    monkeypatch.setattr(store, "stamp_token_last_used", lambda h: None)
    app = _make_app()
    yield app.test_client()
    bearer.reset_brake_state()


def _rpc(client, body, headers=None, raw=None):
    payload = raw if raw is not None else json.dumps(body)
    return client.post(
        "/mcp",
        data=payload,
        content_type="application/json",
        headers={**AUTH, **(headers or {})},
    )


# ── Transport rules ─────────────────────────────────────────────────────

def test_parse_error_returns_minus_32700(client):
    resp = _rpc(client, None, raw="{not json")
    assert resp.status_code == 200
    assert resp.get_json()["error"]["code"] == -32700


def test_batch_array_rejected(client):
    resp = _rpc(client, [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert resp.get_json()["error"]["code"] == -32600


def test_invalid_envelope_rejected(client):
    resp = _rpc(client, {"id": 1, "method": "ping"})
    assert resp.get_json()["error"]["code"] == -32600


def test_unknown_method_returns_minus_32601(client):
    resp = _rpc(client, {"jsonrpc": "2.0", "id": 7, "method": "resources/list"})
    body = resp.get_json()
    assert body["error"]["code"] == -32601
    assert body["id"] == 7


def test_notification_returns_202_empty(client):
    resp = _rpc(
        client, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert resp.status_code == 202
    assert resp.data == b""


def test_ping(client):
    resp = _rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.get_json() == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_get_and_delete_are_405(client):
    # Explicit 405 route avoids Flask HTML 405 and Advertised OPTIONS (no SSE or session delete).
    for resp in (client.get("/mcp", headers=AUTH),
                 client.delete("/mcp", headers=AUTH)):
        assert resp.status_code == 405
        assert resp.headers["Allow"] == "POST"
        assert resp.get_json() == {"error": "method_not_allowed"}


# ── Protocol-version header ─────────────────────────────────────────────

def test_unsupported_protocol_version_header_400(client):
    resp = _rpc(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"MCP-Protocol-Version": "2020-01-01"},
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["id"] == 1
    assert body["error"]["code"] == mcp_pkg.protocol.UNSUPPORTED_PROTOCOL_VERSION
    assert body["error"]["data"] == {
        "supported": list(mcp_pkg.SUPPORTED_PROTOCOL_VERSIONS),
        "requested": "2020-01-01",
    }


def test_supported_protocol_version_headers_accepted(client):
    for version in ("2025-11-25", "2025-06-18", "2025-03-26"):
        resp = _rpc(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"MCP-Protocol-Version": version},
        )
        assert resp.status_code == 200
    resp_modern = _rpc(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "ping"},
    )
    assert resp_modern.status_code == 200


# ── initialize ──────────────────────────────────────────────────────────

def _initialize(client, protocol_version):
    params = {"capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
    if protocol_version is not None:
        params["protocolVersion"] = protocol_version
    resp = _rpc(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params},
    )
    return resp.get_json()["result"]


def test_initialize_echoes_supported_version(client):
    assert _initialize(client, "2025-03-26")["protocolVersion"] == "2025-03-26"
    assert _initialize(client, "2026-07-28")["protocolVersion"] == "2026-07-28"


def test_initialize_unsupported_version_returns_newest(client):
    assert _initialize(client, "1999-01-01")["protocolVersion"] == "2025-11-25"


def test_initialize_missing_version_returns_newest(client):
    assert _initialize(client, None)["protocolVersion"] == "2025-11-25"


def test_initialize_shape(client):
    result = _initialize(client, "2025-06-18")
    assert result["serverInfo"]["name"] == "pallas-athena"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    instructions = result["instructions"]
    assert "CORRECT" in instructions
    assert "create_note" in instructions
    assert "complete_dossier" in instructions
    assert "athena:write" in instructions
    assert "refuse d'écraser" in instructions
    assert "idempotency_key" in instructions
    assert "dry_run" not in instructions
    assert "relire" in instructions
    import mcp.tools as _tools
    desc = {name: spec["description"] for name, spec in _tools.TOOLS.items()}
    assert instructions.startswith(disclosure.safety_core_en())
    assert len(instructions.encode("utf-8")) <= 8_000
    assert "n'alloue JAMAIS" in instructions
    assert "brouillon" in instructions
    assert "inscrire un paiement hors des registres comptables" in instructions
    assert "rien SUPPRIMER" in instructions
    assert "Ne jamais supprimer une écriture comptable" in instructions
    assert "Ne jamais virer des fonds du fidéicommis entre dossiers" in instructions
    assert "Ne jamais retirer du fidéicommis en espèces" in instructions
    assert "Ne jamais afficher de numéro de transit ou de compte bancaire." in instructions
    assert "trust accounting" not in instructions
    assert "jusqu'à annulation (`update_invoice` `annulée`)" in desc["import_invoice"]
    assert "ENVOYER une facture (marquer envoyée n'envoie rien)" in (
        instructions)
    assert "marquer payée une facture par changement de statut" in instructions
    assert "never changes an invoice's status" not in instructions
    assert "It never allocates an invoice number" not in instructions
    assert "corrige un brouillon" in instructions
    assert "Sources gelées (sauf phase via `set_*_phase_bulk`) jusqu'à annulation" in (
        desc["create_invoice"])
    assert "référence du PDF client « Estimation »" in (
        desc["create_budget_version"])
    assert "se libère" not in instructions and "frees the number" not in instructions
    assert "la facture annulée garde son n°" in (
        desc["import_invoice"])
    assert "ne rouvre jamais une tâche close (utilisez `reopen_task`)" in instructions
    assert "Ne jamais défaire silencieusement une annulation" in instructions
    assert "cinq familles" not in instructions and "five families" not in instructions
    families = [f for f in disclosure.FAMILIES if f.tools]
    reads = len(set(tools.TOOLS) - tools.WRITE_TOOLS)
    assert (f"OUTILS : {reads} en lecture ; {len(tools.WRITE_TOOLS)} en "
            f"écriture, en {len(families)} familles :") in instructions
    assert "ACCOUNTING: `record_trust_entry`" in instructions
    assert "`get_admin_ledger`" in instructions
    assert "athena:comptabilite" not in instructions
    assert "Accounting tools appear only under" not in instructions
    assert "`expected_etag`" in instructions
    assert "NE PAS réessayer" in instructions
    assert "`updated_via`" in instructions
    assert "`set_time_entry_phase_bulk`" in instructions
    assert "`set_expense_phase_bulk`" in instructions
    assert "DOSSIERS: " in instructions and "CONTACTS: " in instructions
    assert "fermé/archivé VIDE sa collection DavX5" in instructions
    assert "MÊME statut + MÊME clé" in (
        desc["set_dossier_status"])
    assert "compte comme NON faite" in instructions
    assert "retire un LIEN, le contact reste" in instructions
    assert "CONFIRMER une vérification d'identité ou de conflits" in instructions
    assert "can never be changed here" not in instructions
    assert "identity verification or conflict-of-interest checks" not in (
        instructions)


# ── tools/list & tools/call ─────────────────────────────────────────────

def test_tools_list_hides_write_tools_from_a_read_only_token(client):
    """Hiding write tools from read-only tokens avoids unthrottled 403 refusal loops."""
    resp = _rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools_list = resp.get_json()["result"]["tools"]
    names = {t["name"] for t in tools_list}
    assert len(tools_list) == len(names)
    assert names == set(tools.TOOLS) - tools.WRITE_TOOLS
    assert "get_admin_ledger" in names
    assert not (names & {"create_note", "append_to_note"})
    assert not (names & tools.ACCOUNTING_WRITE_TOOLS)
    for tool in tools_list:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["openWorldHint"] is False
        assert tool["inputSchema"]["additionalProperties"] is False
    assert "nextCursor" not in resp.get_json()["result"]


# ── Write-scope enforcement ─────────────────────────────────────────────

@pytest.fixture()
def write_client(monkeypatch):
    bearer.reset_brake_state()
    doc = {
        "token_type": "access",
        "client_id": "client-1",
        "scope": "athena:read athena:write",
        "resource": None,
        "family_id": "fam-1",
        "revoked": False,
        "expire_at": datetime.now(UTC) + timedelta(hours=1),
    }
    monkeypatch.setattr(store, "get_token", lambda h: dict(doc))
    monkeypatch.setattr(store, "stamp_token_last_used", lambda h: None)
    app = _make_app()
    yield app.test_client()
    bearer.reset_brake_state()


def _call_write(cl, rid=1):
    return _rpc(cl, {
        "jsonrpc": "2.0", "id": rid, "method": "tools/call",
        "params": {
            "name": "create_note",
            "arguments": {"dossier_id": "d1", "title": "T", "content": "C"},
        },
    })


def test_tools_list_advertises_write_tools_to_a_write_token(write_client):
    tools_list = _rpc(
        write_client, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    ).get_json()["result"]["tools"]
    by_name = {t["name"]: t for t in tools_list}
    assert len(tools_list) == len(by_name) == len(tools.TOOLS)
    assert set(by_name) == set(tools.TOOLS)
    for name in ("create_note", "append_to_note"):
        assert by_name[name]["annotations"]["readOnlyHint"] is False
        assert by_name[name]["annotations"]["destructiveHint"] is False
    for name in tools.ACCOUNTING_WRITE_TOOLS:
        assert by_name[name]["annotations"]["readOnlyHint"] is False
    assert by_name["get_admin_ledger"]["annotations"]["readOnlyHint"] is True


def test_write_refusal_is_403_with_a_challenge_not_a_200_internal_error(
    client, monkeypatch
):
    """403 write refusal must bypass endpoint's generic except block to preserve WWW-Authenticate challenge."""
    def must_not_run(args):
        pytest.fail("a scope refusal must not reach the handler")

    monkeypatch.setattr(handlers, "create_note", must_not_run)
    resp = _call_write(client)
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "insufficient_scope"
    challenge = resp.headers["WWW-Authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="athena:write"' in challenge


def test_write_still_refused_on_the_second_call_when_the_cache_is_warm(client):
    """Warm bearer success cache must still enforce scope checks on write calls."""
    assert _call_write(client, rid=1).status_code == 403
    # Second call goes through _check_success_cache, not Firestore.
    second = _call_write(client, rid=2)
    assert second.status_code == 403
    assert second.get_json()["error"] == "insufficient_scope"


def test_write_tool_is_dispatched_when_the_scope_is_granted(
    write_client, monkeypatch
):
    seen = {}

    def _stub(args):
        seen.update(args)
        return {"created": True, "note": {"id": "n1", "dossier_id": "d1",
                                          "content_length": 1}, "dav_synced": True}

    monkeypatch.setattr(handlers, "create_note", _stub)
    body = _call_write(write_client).get_json()
    assert seen["dossier_id"] == "d1"
    assert body["result"]["isError"] is False


def test_revoked_token_cannot_write_even_while_the_cache_is_warm(
    write_client, monkeypatch
):
    monkeypatch.setattr(
        handlers, "create_note",
        lambda args: {"created": True, "note": {"id": "n1"}, "dav_synced": True},
    )
    assert _call_write(write_client, rid=1).get_json()["result"]["isError"] is False

    revoked = {
        "token_type": "access", "client_id": "client-1",
        "scope": "athena:read athena:write", "resource": None,
        "family_id": "fam-1", "revoked": True,
        "expire_at": datetime.now(UTC) + timedelta(hours=1),
    }
    monkeypatch.setattr(store, "get_token", lambda h: dict(revoked))
    second = _call_write(write_client, rid=2)
    assert second.status_code == 403
    assert second.get_json()["error"] == "insufficient_scope"


# ── Accounting tool dispatch specs ────────────────────────────────────

_RETIRED_SCOPE = "athena:comptabilite"

_ACCOUNTING_CALLS = {
    "record_trust_entry": {
        "account_id": "acc-1", "direction": "recette",
        "purpose": "dépôt_client", "amount_cents": 100,
        "date": "2026-10-01", "method": "chèque",
        "idempotency_key": "cle-comptable-fid-1",
    },
    "record_admin_entry": {
        "account_id": "acc-1", "kind": "dépense", "amount_cents": 100,
        "date": "2026-10-01", "method": "chèque",
        "idempotency_key": "cle-comptable-adm-1",
    },
    "update_admin_entry": {
        "tx_id": "tx-1", "expected_etag": "etag-1",
        "idempotency_key": "cle-comptable-maj-1",
    },
    "clear_register_entries": {
        "register": "admin", "tx_ids": ["tx-1"], "cleared_date": "2026-10-01",
        "idempotency_key": "cle-comptable-cmp-1",
    },
    "reverse_register_entry": {
        "register": "admin", "tx_id": "tx-1", "reason": "Erreur de saisie",
        "idempotency_key": "cle-comptable-cp-1",
    },
}


def _token_doc(scope: str, **over) -> dict:
    doc = {
        "token_type": "access", "client_id": "client-1",
        "scope": scope, "resource": None,
        "family_id": "fam-1", "revoked": False,
        "expire_at": datetime.now(UTC) + timedelta(hours=1),
    }
    doc.update(over)
    return doc


@pytest.fixture()
def accounting_handlers(monkeypatch):
    """Accounting write handlers replaced by recorders to prove dispatch or pre-handler refusal."""
    bearer.reset_brake_state()
    calls: list = []
    for name in tools.ACCOUNTING_WRITE_TOOLS:
        def recorder(args, _name=name):
            calls.append((_name, dict(args)))
            return {"recorded": True}

        monkeypatch.setattr(handlers, tools.TOOLS[name]["handler"], recorder)
    yield calls
    bearer.reset_brake_state()


def _client_for(monkeypatch, scope: str):
    monkeypatch.setattr(store, "get_token", lambda h: _token_doc(scope))
    monkeypatch.setattr(store, "stamp_token_last_used", lambda h: None)
    return _make_app().test_client()


def _listed(cl) -> set:
    body = _rpc(cl, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).get_json()
    return {t["name"] for t in body["result"]["tools"]}


@pytest.mark.parametrize("scope", ["athena:read", f"athena:read {_RETIRED_SCOPE}"])
def test_a_read_only_token_neither_sees_nor_reaches_an_accounting_write(
    accounting_handlers, monkeypatch, caplog, scope
):
    cl = _client_for(monkeypatch, scope)
    listed = _listed(cl)
    assert not listed & tools.WRITE_TOOLS
    assert "get_admin_ledger" in listed

    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        for rid, name in enumerate(sorted(_ACCOUNTING_CALLS), 1):
            resp = _call(cl, name, _ACCOUNTING_CALLS[name], rid=rid)
            assert resp.status_code == 403, name
            assert resp.get_json()["error"] == "insufficient_scope"
            assert 'scope="athena:write"' in resp.headers["WWW-Authenticate"]
    assert accounting_handlers == []
    refused = _events(caplog, "mcp_write_refused")
    assert [(r["reason"], r["tool"]) for r in refused] == [
        ("insufficient_scope", name) for name in sorted(_ACCOUNTING_CALLS)]


@pytest.mark.parametrize("name", sorted(_ACCOUNTING_CALLS))
def test_a_write_token_reaches_every_accounting_write(
    accounting_handlers, monkeypatch, caplog, name
):
    cl = _client_for(monkeypatch, "athena:read athena:write")
    assert name in _listed(cl)
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(cl, name, _ACCOUNTING_CALLS[name]).get_json()
    assert body["result"]["isError"] is False
    assert accounting_handlers == [(name, _ACCOUNTING_CALLS[name])]
    (write,) = _events(caplog, "mcp_write")
    assert write["tool"] == name
    assert not _events(caplog, "mcp_write_refused")


@pytest.mark.parametrize("narrowed", ["athena:read", f"athena:read {_RETIRED_SCOPE}"])
@pytest.mark.parametrize("name", sorted(_ACCOUNTING_CALLS))
def test_revalidation_stops_an_accounting_write_once_the_live_token_lost_write(
    accounting_handlers, monkeypatch, caplog, name, narrowed
):
    """Write-time revalidation checks the live stored token even while the bearer success cache is warm."""
    cl = _client_for(monkeypatch, "athena:read athena:write")
    first = _call(cl, name, _ACCOUNTING_CALLS[name], rid=1).get_json()
    assert first["result"]["isError"] is False
    assert len(accounting_handlers) == 1

    monkeypatch.setattr(store, "get_token", lambda h: _token_doc(narrowed))
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        resp = _call(cl, name, _ACCOUNTING_CALLS[name], rid=2)
    assert resp.status_code == 403
    assert 'scope="athena:write"' in resp.headers["WWW-Authenticate"]
    assert len(accounting_handlers) == 1
    (auth,) = _events(caplog, "mcp_auth_failure")
    assert auth["reason"] == "write_revalidation_failed"
    assert auth["tool"] == name
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "insufficient_scope"
    assert refused["tool"] == name


def test_revalidate_for_write_checks_the_scope_it_is_given(monkeypatch):
    from flask import g

    app = _make_app()
    monkeypatch.setattr(
        store, "get_token", lambda h: _token_doc("athena:read athena:write"))
    with app.test_request_context("/mcp"):
        g.mcp_token_hash = "h" * 64
        with pytest.raises(bearer.ScopeRequired) as exc:
            bearer.revalidate_for_write("test:other", "zz_test")
        assert exc.value.scope == "test:other"
        assert exc.value.tool == "zz_test"
        bearer.revalidate_for_write("athena:write", "record_trust_entry")
        bearer.revalidate_for_write("athena:write", "create_note")

    monkeypatch.setattr(
        store, "get_token", lambda h: _token_doc(f"athena:read {_RETIRED_SCOPE}"))
    with app.test_request_context("/mcp"):
        g.mcp_token_hash = "h" * 64
        with pytest.raises(bearer.ScopeRequired) as exc:
            bearer.revalidate_for_write("athena:write", "record_trust_entry")
        assert exc.value.scope == "athena:write"
        assert exc.value.tool == "record_trust_entry"


@pytest.mark.parametrize("scope", [
    "athena:read", "athena:read athena:write", f"athena:read {_RETIRED_SCOPE}",
])
def test_initialize_tells_every_token_the_same_instructions(monkeypatch, scope):
    bearer.reset_brake_state()
    cl = _client_for(monkeypatch, scope)
    instructions = _initialize(cl, "2025-06-18")["instructions"]
    assert instructions == endpoint.INSTRUCTIONS
    assert "ACCOUNTING: `record_trust_entry`" in instructions
    assert "`get_admin_ledger`" in instructions
    assert ("Les outils d'écriture n'apparaissent que si l'avocat a accordé "
            "la portée `athena:write`.") in instructions
    bearer.reset_brake_state()


@pytest.mark.parametrize("scope, expected", [
    ("athena:read", 37),
    ("athena:read athena:write", 92),
    (f"athena:read {_RETIRED_SCOPE}", 37),
    (f"athena:read athena:write {_RETIRED_SCOPE}", 92),
])
def test_tools_list_counts_per_token_are_the_train_s_checklist(
    monkeypatch, scope, expected
):
    bearer.reset_brake_state()
    assert len(tools.TOOLS) == 92 and len(tools.WRITE_TOOLS) == 55
    assert tools.ACCOUNTING_WRITE_TOOLS == set(_ACCOUNTING_CALLS) == {
        "record_trust_entry", "record_admin_entry", "update_admin_entry",
        "clear_register_entries", "reverse_register_entry",
    }
    listed = _listed(_client_for(monkeypatch, scope))
    assert len(listed) == expected
    assert {"get_admin_ledger", "get_admin_receipt"} <= listed
    writes = "athena:write" in scope.split()
    assert (listed >= tools.ACCOUNTING_WRITE_TOOLS) is writes
    if not writes:
        assert not listed & tools.WRITE_TOOLS
    bearer.reset_brake_state()


def test_tools_call_unknown_tool(client):
    resp = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "drop_tables", "arguments": {}},
        },
    )
    body = resp.get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "Unknown tool" in body["result"]["content"][0]["text"]


def test_tools_call_invalid_arguments(client):
    resp = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_agenda", "arguments": {"days_ahead": 900}},
        },
    )
    body = resp.get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "days_ahead" in body["result"]["content"][0]["text"]


def test_tools_call_unknown_argument_rejected(client):
    resp = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_agenda", "arguments": {"bogus": 1}},
        },
    )
    body = resp.get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "bogus" in body["result"]["content"][0]["text"]


def _call_parse_tool(client, headers=None):
    return _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "parse_court_file_number",
                "arguments": {"court_file_number": "500-05-123456-241"},
            },
        },
        headers=headers,
    )


def test_tools_call_success_envelope(client):
    result = _call_parse_tool(client).get_json()["result"]
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["tribunal"] == "Cour supérieure"
    assert payload["palais_de_justice"] == "Montréal"
    assert "structuredContent" not in result


def test_tools_call_omits_structured_content_across_revisions(client):
    for headers in (
        {"MCP-Protocol-Version": "2025-06-18"},
        {"MCP-Protocol-Version": "2025-11-25"},
        {
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "parse_court_file_number",
        },
    ):
        result = _call_parse_tool(client, headers=headers).get_json()["result"]
        assert "structuredContent" not in result
        payload = json.loads(result["content"][0]["text"])
        assert payload["tribunal"] == "Cour supérieure"


def test_tool_exception_is_error_result_not_protocol_error(client, monkeypatch):
    def boom(args):
        raise RuntimeError("firestore exploded")

    monkeypatch.setattr(handlers, "parse_court_file_number", boom)
    body = _call_parse_tool(client).get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True


def test_tool_argument_error_maps_to_is_error_result(client):
    resp = _rpc(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "compute_judicial_deadline",
                "arguments": {
                    "start_date": "not-a-date",
                    "delay_days": 10,
                    "direction": "after",
                },
            },
        },
    )
    body = resp.get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "start_date" in body["result"]["content"][0]["text"]


# ── Refusal logging, replays, and revalidation ─────────────────────────


def _events(caplog, event):
    return [
        r.json_fields for r in caplog.records
        if r.name == "pallas.mcp"
        and getattr(r, "json_fields", {}).get("event") == event
    ]


def _logged_text(caplog) -> str:
    return "\n".join(
        f"{r.getMessage()} {getattr(r, 'json_fields', '')} {r.exc_text or ''}"
        for r in caplog.records
    )


def _call(cl, name, arguments, rid=1):
    return _rpc(cl, {
        "jsonrpc": "2.0", "id": rid, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })


def _forbid_handler(monkeypatch, name="create_note"):
    def forbidden(args):
        pytest.fail("a schema refusal must not reach the handler")

    monkeypatch.setattr(handlers, name, forbidden)


def test_a_schema_refused_write_is_logged_by_count_never_by_text(
    write_client, monkeypatch, caplog
):
    _forbid_handler(monkeypatch)
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(write_client, "create_note", {
            "dossier_id": "d1", "title": "T",
            "champ_SECRET_inconnu": "valeur SECRÈTE",
        }).get_json()

    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "champ_SECRET_inconnu" in body["result"]["content"][0]["text"]
    assert _events(caplog, "mcp_write_refused") == [{
        "event": "mcp_write_refused", "outcome": "refused",
        "tool": "create_note", "reason": "schema_invalid", "error_count": 2,
    }]
    assert not _events(caplog, "mcp_write")
    assert not _events(caplog, "mcp_tool_call")
    assert "SECRET" not in _logged_text(caplog)


def test_a_bulk_creator_s_schema_refusal_names_each_row_through_the_endpoint(
    write_client, monkeypatch, caplog
):
    """Endpoint schema validation locates bulk item errors by path (e.g. entries[12].hours)."""
    _forbid_handler(monkeypatch, "create_time_entries_bulk")
    rows = [{"dossier_id": "d1", "date": "2026-09-28", "hours": 1.5,
             "description": "Rédaction"} for _ in range(50)]
    rows[12]["hours"] = 30
    del rows[37]["hours"]
    rows[44]["phase"] = "XYZ"
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(write_client, "create_time_entries_bulk", {
            "entries": rows, "idempotency_key": "cle-lot-endpoint",
        }).get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    message = body["result"]["content"][0]["text"]
    assert "`entries[12].hours` doit être <= 24" in message
    assert "`entries[37].hours` est requis" in message
    assert "`entries[44].phase` doit valoir l'une des valeurs" in message
    assert "; `hours`" not in message and not message.startswith("`hours`")
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "schema_invalid"
    assert refused["error_count"] == 3


def test_non_object_arguments_to_a_write_are_a_schema_refusal(
    write_client, monkeypatch, caplog
):
    _forbid_handler(monkeypatch)
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(write_client, "create_note", ["SECRET"]).get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert body["result"]["content"][0]["text"] == "arguments must be an object"
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "schema_invalid"
    assert refused["error_count"] == 1
    assert "SECRET" not in _logged_text(caplog)


def test_a_read_tool_schema_refusal_logs_no_write_refusal(client, caplog):
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(client, "get_agenda", {"days_ahead": 900}).get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert not _events(caplog, "mcp_write_refused")


def test_a_handler_refused_write_is_logged_by_reason_never_by_text(
    write_client, monkeypatch, caplog
):
    def refuse(args):
        raise tools.ToolArgumentError(
            "La note « Stratégie SECRÈTE contre Tremblay » est introuvable."
        )

    monkeypatch.setattr(handlers, "create_note", refuse)
    dossier_id = "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(write_client, "create_note", {
            "dossier_id": dossier_id, "title": "T", "content": "C",
        }).get_json()

    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "SECRÈTE" in body["result"]["content"][0]["text"]
    assert _events(caplog, "mcp_write_refused") == [{
        "event": "mcp_write_refused", "outcome": "refused",
        "tool": "create_note", "reason": "argument_refused",
        "dossier_id": dossier_id,
    }]
    assert not _events(caplog, "mcp_write")
    assert "SECRÈTE" not in _logged_text(caplog)
    assert "Tremblay" not in _logged_text(caplog)


@pytest.mark.parametrize("dossier_id", [
    "Tremblay c. Lavoie",
    "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f\n",            # Trailing newline tests regex $ vs \Z anchoring.
    "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f Tremblay",
])
def test_a_refused_dossier_id_that_is_not_id_shaped_is_not_logged(
    write_client, monkeypatch, caplog, dossier_id
):
    """Non-UUID dossier_id values must never reach logs (pasted titles are not scrubbed)."""
    def refuse(args):
        raise tools.ToolArgumentError("Dossier introuvable.")

    monkeypatch.setattr(handlers, "create_note", refuse)
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        _call(write_client, "create_note", {
            "dossier_id": dossier_id, "title": "T", "content": "C",
        })
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "argument_refused"
    assert "dossier_id" not in refused
    assert "Tremblay" not in str(refused)


@pytest.mark.parametrize("given, logged", [
    ("Tremblay c. Lavoie", None),
    ("0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f\n", None),     # Trailing newline tests regex $ vs \Z anchoring.
    ("0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f",
     "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"),
])
def test_the_span_and_the_tool_call_line_carry_only_an_id_shaped_dossier(
    client, monkeypatch, caplog, given, logged
):
    """Successful calls also scrub non-UUID dossier_id values from mcp.tool.* spans and mcp_tool_call logs."""
    spans = []

    class _Span:
        def __init__(self, name, **attrs):
            spans.append((name, attrs))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(endpoint, "span", _Span)
    monkeypatch.setattr(handlers, "list_notes", lambda args: {"notes": []})
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(client, "list_notes", {"dossier_id": given}).get_json()
    assert "error" not in body
    ((name, attrs),) = [(n, a) for n, a in spans if n.startswith("mcp.tool.")]
    assert name == "mcp.tool.list_notes"
    (call,) = _events(caplog, "mcp_tool_call")
    if logged is None:
        assert "dossier_id" not in attrs and "dossier_id" not in call
        assert "Tremblay" not in _logged_text(caplog)
    else:
        assert attrs == {"dossier_id": logged}
        assert call["dossier_id"] == logged


def test_a_read_tool_handler_refusal_logs_no_write_refusal(client, caplog):
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(client, "compute_judicial_deadline", {
            "start_date": "not-a-date", "delay_days": 10,
            "direction": "after",
        }).get_json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert not _events(caplog, "mcp_write_refused")


@pytest.fixture()
def run_write_note(monkeypatch):
    """create_note stub routed through real run_write on shared fake Firestore."""
    install_fake(monkeypatch, write_support)
    executed = []

    def create_note(args):
        def execute():
            executed.append(args["title"])
            return {
                "created": True, "ctag_bumped": True, "dav_synced": True,
                "note": {"id": "n1", "dossier_id": args["dossier_id"],
                         "content_length": len(args["content"])},
            }
        return write_support.run_write("create_note", args, execute)

    monkeypatch.setattr(handlers, "create_note", create_note)
    return executed


def _note_args(title="T", key="cle-de-replay-1"):
    return {"dossier_id": "d1", "title": title, "content": "C",
            "idempotency_key": key}


def test_a_replay_logs_no_ctag_bump(write_client, run_write_note, caplog):
    """Replayed results preserve ctag_bumped=True in the tool payload without logging a new CTag bump."""
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        first = _call(write_client, "create_note", _note_args(), rid=1)
        second = _call(write_client, "create_note", _note_args(), rid=2)

    assert run_write_note == ["T"]
    writes = _events(caplog, "mcp_write")
    assert [(w["idempotent_replay"], w["ctag_bumped"]) for w in writes] == [
        (False, True), (True, False),
    ]
    notes = _events(caplog, "mcp_note_written")
    assert [n["ctag_bumped"] for n in notes] == [True, False]
    assert first.get_json()["result"]["isError"] is False
    replayed = json.loads(second.get_json()["result"]["content"][0]["text"])
    assert replayed["idempotent_replay"] is True
    assert replayed["ctag_bumped"] is True


def test_a_key_conflict_is_logged_under_its_own_reason(
    write_client, run_write_note, caplog
):
    _call(write_client, "create_note", _note_args(title="A"), rid=1)
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(
            write_client, "create_note", _note_args(title="B SECRET"), rid=2
        ).get_json()

    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "idempotency_key" in body["result"]["content"][0]["text"]
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "idempotency_conflict"
    assert refused["tool"] == "create_note"
    assert run_write_note == ["A"]
    assert "SECRET" not in _logged_text(caplog)


# ── Post-commit failure ─────────────────────────────────────────────────

_NOTE_ID = "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"
_DOSSIER_ID = "9d1c2b3a-4e5f-4a6b-8c7d-0e1f2a3b4c5d"


@pytest.fixture()
def partial_note(monkeypatch):
    """create_note stub that notes a commit in run_write and then raises."""
    install_fake(monkeypatch, write_support)
    executed = []

    def create_note(args):
        def execute():
            executed.append(args["title"])
            from models import provenance
            provenance.note_commit("notes", _NOTE_ID)
            raise RuntimeError("bump exploded — titre SECRET")
        return write_support.run_write("create_note", args, execute)

    monkeypatch.setattr(handlers, "create_note", create_note)
    return executed


def _partial_args(key="cle-partielle-1"):
    return {"dossier_id": _DOSSIER_ID, "title": "T", "content": "C",
            "idempotency_key": key}


def test_a_committed_then_failed_write_says_so_and_is_never_retryable(
    write_client, partial_note, caplog
):
    """Post-commit failures return an isError result (never retryable -32602) saying ENREGISTRÉE — NE PAS RÉESSAYER."""
    with caplog.at_level(logging.INFO):
        body = _call(write_client, "create_note", _partial_args()).get_json()

    assert "error" not in body
    result = body["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "ENREGISTRÉE" in text and "NE PAS RÉESSAYER" in text
    assert "internal error" not in text.lower()
    assert _NOTE_ID in text
    assert "SECRET" not in text

    (partial,) = _events(caplog, "mcp_write_partial")
    assert partial == {
        "event": "mcp_write_partial", "outcome": "failure",
        "tool": "create_note", "entity_id": _NOTE_ID,
        "dossier_id": _DOSSIER_ID, "collection": "notes", "rows": 1,
        "idempotent_replay": False,
    }
    (call,) = _events(caplog, "mcp_tool_call")
    assert call["outcome"] == "failure"
    assert not _events(caplog, "mcp_write")
    assert not _events(caplog, "mcp_write_refused")
    unexpected = [r for r in caplog.records if r.name == "pallas.unexpected"]
    assert [r.getMessage() for r in unexpected] == [
        "mcp write failed after its commit point"]
    # Audit/span carry IDs only; exception text stays in the ERROR traceback.
    assert "SECRET" not in "\n".join(
        f"{r.getMessage()} {getattr(r, 'json_fields', '')}"
        for r in caplog.records if r.name == "pallas.mcp")


def test_the_client_reads_the_committed_sentence_never_the_error_rendered(
    write_client, monkeypatch
):
    """Endpoint emits client_message rather than str(exc) to prevent message/traceback leaks."""
    class _Rendered(tools.CommittedWriteError):
        def __str__(self) -> str:
            return "Traceback (most recent call last): titre SECRET"

    def create_note(args):
        raise _Rendered("create_note", _NOTE_ID, _DOSSIER_ID, collection="notes")

    monkeypatch.setattr(handlers, "create_note", create_note)
    body = _call(write_client, "create_note", _partial_args()).get_json()

    assert body["result"]["isError"] is True
    text = body["result"]["content"][0]["text"]
    assert "SECRET" not in text and "Traceback" not in text
    assert text == tools.CommittedWriteError(
        "create_note", _NOTE_ID, _DOSSIER_ID, collection="notes"
    ).client_message


def test_a_same_key_retry_of_a_committed_write_repeats_the_warning(
    write_client, partial_note, caplog
):
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        _call(write_client, "create_note", _partial_args(), rid=1)
        body = _call(write_client, "create_note", _partial_args(), rid=2).get_json()

    assert partial_note == ["T"]
    assert body["result"]["isError"] is True
    assert "NE PAS RÉESSAYER" in body["result"]["content"][0]["text"]
    partials = _events(caplog, "mcp_write_partial")
    assert [p["idempotent_replay"] for p in partials] == [False, True]
    assert partials[1]["entity_id"] == _NOTE_ID


def test_an_in_flight_key_is_refused_under_its_own_reason(
    write_client, run_write_note, caplog, monkeypatch
):
    args = _note_args()
    fingerprint = write_support.args_fingerprint(args)
    now = datetime.now(UTC)
    fake = write_support.db
    fake.seed(
        f"{write_support.COLLECTION}/"
        f"{write_support._doc_id('create_note', args['idempotency_key'])}",
        {"tool": "create_note", "args_fingerprint": fingerprint,
         "status": "pending", "claim_id": "c1", "claimed_at": now,
         "created_at": now, "expire_at": now + write_support.IDEMPOTENCY_TTL},
    )
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        body = _call(write_client, "create_note", args).get_json()

    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "MÊME clé" in body["result"]["content"][0]["text"]
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "idempotency_in_flight"
    assert run_write_note == []


def _accept_note(monkeypatch):
    monkeypatch.setattr(
        handlers, "create_note",
        lambda args: {"created": True, "note": {"id": "n1"}, "dav_synced": True},
    )


def test_a_revalidation_refusal_names_the_tool(write_client, monkeypatch, caplog):
    _accept_note(monkeypatch)
    assert _call_write(write_client, rid=1).get_json()["result"]["isError"] is False

    revoked = {
        "token_type": "access", "client_id": "client-1",
        "scope": "athena:read athena:write", "resource": None,
        "family_id": "fam-1", "revoked": True,
        "expire_at": datetime.now(UTC) + timedelta(hours=1),
    }
    monkeypatch.setattr(store, "get_token", lambda h: dict(revoked))
    with caplog.at_level(logging.INFO, logger="pallas.mcp"):
        assert _call_write(write_client, rid=2).status_code == 403

    (auth,) = _events(caplog, "mcp_auth_failure")
    assert auth["reason"] == "write_revalidation_failed"
    assert auth["tool"] == "create_note"
    assert auth["client_id"] == "client-1"
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["reason"] == "insufficient_scope"
    assert refused["tool"] == "create_note"


def test_an_unreachable_revalidation_is_refused_and_names_the_tool(
    write_client, monkeypatch, caplog
):
    _accept_note(monkeypatch)
    assert _call_write(write_client, rid=1).get_json()["result"]["isError"] is False

    def outage(_hash):
        raise RuntimeError("firestore down")

    def must_not_write(args):
        pytest.fail("a refused revalidation must not write")

    monkeypatch.setattr(store, "get_token", outage)
    monkeypatch.setattr(handlers, "create_note", must_not_write)
    with caplog.at_level(logging.INFO):
        assert _call_write(write_client, rid=2).status_code == 403

    unexpected = [
        r.json_fields for r in caplog.records if r.name == "pallas.unexpected"
    ]
    assert [u.get("tool") for u in unexpected] == ["create_note"]
    (refused,) = _events(caplog, "mcp_write_refused")
    assert refused["tool"] == "create_note"


# ── Every refusal reason is a stable code, and documented ──────────────

_MCP_DIR = pathlib.Path(ATHENA_DIR) / "mcp"
_REASON_CODE = re.compile(r"^[a-z][a-z0-9_]*$")


def _refusal_reasons_in_source() -> dict:
    """AST-collected write refusal reasons from ToolArgumentError, log_mcp_event, and _log_write_refused."""
    raised, logged, non_literal = set(), set(), []
    for path in sorted(_MCP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                fname = func.id
            elif isinstance(func, ast.Attribute):
                fname = func.attr
            else:
                continue
            reason_kw = next(
                (k.value for k in node.keywords if k.arg == "reason"), None
            )
            if fname == "ToolArgumentError" and reason_kw is not None:
                if isinstance(reason_kw, ast.Constant):
                    raised.add(reason_kw.value)
                else:
                    non_literal.append(f"{path.name}:{node.lineno}")
            elif (
                fname == "log_mcp_event" and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "mcp_write_refused"
                and isinstance(reason_kw, ast.Constant)
            ):
                logged.add(reason_kw.value)
            elif (
                fname == "_log_write_refused" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
            ):
                logged.add(node.args[1].value)
    return {"raised": raised, "logged": logged, "non_literal": non_literal}


def test_every_refusal_reason_is_a_stable_code_and_documented():
    found = _refusal_reasons_in_source()
    # ToolArgumentError reason must be a literal code so message fragments cannot enter logs.
    assert not found["non_literal"], found["non_literal"]
    reasons = found["raised"] | found["logged"] | {tools.DEFAULT_REFUSAL_REASON}
    assert found["logged"] >= {"insufficient_scope", "schema_invalid"}
    assert reasons >= {
        "insufficient_scope", "schema_invalid", "argument_refused",
        "idempotency_conflict", "idempotency_in_flight", "stale_etag",
    }, reasons
    bad = sorted(r for r in reasons if not _REASON_CODE.match(str(r)))
    assert not bad, bad

    doc = (pathlib.Path(ATHENA_DIR).parent / "OBSERVABILITY.md").read_text(
        encoding="utf-8"
    )
    (row,) = [
        line for line in doc.splitlines()
        if line.startswith("| `mcp_write_refused` |")
    ]
    undocumented = sorted(r for r in reasons if f"`{r}`" not in row)
    assert not undocumented, (
        f"mcp_write_refused reasons missing from OBSERVABILITY.md: {undocumented}"
    )


def test_the_refusal_helper_logs_write_tools_only():
    seen = []
    with mock.patch.object(
        endpoint, "log_mcp_event", lambda *a, **k: seen.append((a, k))
    ):
        endpoint._log_write_refused("get_agenda", "schema_invalid", error_count=1)
        assert seen == []
        endpoint._log_write_refused("create_note", "schema_invalid", error_count=3)
    assert seen == [(
        ("mcp_write_refused", "refused"),
        {"tool": "create_note", "reason": "schema_invalid", "error_count": 3},
    )]
