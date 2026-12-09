"""Tests for the MCP tool layer: validator, formatting, and handlers."""

import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import mcp.handlers as handlers
    import mcp.tools as tools

from pagination import decode_cursor, encode_cursor
from tz import MTL


def _stub_dossier_reads(monkeypatch, reader) -> None:
    """Stub both strict and fail-open dossier readers; otherwise strict reads hit the MagicMock client."""
    monkeypatch.setattr(handlers.dossier_model, "get_dossier", reader)
    monkeypatch.setattr(handlers.dossier_model, "get_dossier_strict", reader)


UTC = timezone.utc
NBSP = " "


# ── Subset schema validator ─────────────────────────────────────────────

_SCHEMA = {
    "type": "object",
    "properties": {
        "days": {"type": "integer", "minimum": 1, "maximum": 90},
        "name": {"type": "string", "maxLength": 5},
        "flag": {"type": "boolean"},
        "ratio": {"type": "number", "minimum": 0.5, "maximum": 2.0},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": 3}},
        "kind": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["days"],
    "additionalProperties": False,
}


def test_validator_accepts_valid_args():
    args = {"days": 90, "name": "abc", "flag": True, "ratio": 1.5,
            "tags": ["ab"], "kind": "a"}
    assert tools.validate_args(_SCHEMA, args) == []


def test_validator_rejects_unknown_key():
    errors = tools.validate_args(_SCHEMA, {"days": 1, "bogus": 1})
    assert any("bogus" in e for e in errors)


def test_validator_enforces_required():
    errors = tools.validate_args(_SCHEMA, {})
    assert any("days" in e and "requis" in e for e in errors)


def test_validator_integer_bounds_and_message():
    errors = tools.validate_args(_SCHEMA, {"days": 0})
    assert any(">= 1" in e for e in errors)
    errors = tools.validate_args(_SCHEMA, {"days": 91})
    assert any("<= 90" in e for e in errors)
    assert tools.validate_args(_SCHEMA, {"days": 1}) == []
    assert tools.validate_args(_SCHEMA, {"days": 90}) == []
    errors = tools.validate_args(_SCHEMA, {"days": "ten"})
    assert errors == ["`days` doit être un entier entre 1 et 90"]


def test_validator_bool_is_not_an_integer():
    errors = tools.validate_args(_SCHEMA, {"days": True})
    assert errors  # bool must not satisfy type: integer.


def test_validator_string_max_length_and_enum():
    assert tools.validate_args(_SCHEMA, {"days": 1, "name": "abcdef"})
    assert tools.validate_args(_SCHEMA, {"days": 1, "kind": "z"})
    assert tools.validate_args(_SCHEMA, {"days": 1, "kind": "b"}) == []


def test_validator_array_items_one_level():
    errors = tools.validate_args(_SCHEMA, {"days": 1, "tags": ["okay-too-long"]})
    assert any("tags[0]" in e for e in errors)
    assert tools.validate_args(_SCHEMA, {"days": 1, "tags": []}) == []
    errors = tools.validate_args(_SCHEMA, {"days": 1, "tags": "no"})
    assert any("array" in e for e in errors)


def test_validator_type_checks():
    assert tools.validate_args(_SCHEMA, {"days": 1, "flag": "yes"})
    assert tools.validate_args(_SCHEMA, {"days": 1, "ratio": "big"})
    assert tools.validate_args(_SCHEMA, "not-an-object")


_BOUNDED = {
    "type": "object",
    "properties": {
        "rows": {"type": "array", "minItems": 1, "maxItems": 3,
                 "items": {"type": "string", "maxLength": 2}},
    },
    "additionalProperties": False,
}


def test_validator_enforces_min_and_max_items():
    assert tools.validate_args(_BOUNDED, {"rows": ["a"]}) == []
    assert tools.validate_args(_BOUNDED, {"rows": ["a", "b", "c"]}) == []
    assert tools.validate_args(_BOUNDED, {"rows": []}) == [
        "`rows` doit contenir au moins 1 élément(s) (0 fourni(s))"
    ]
    assert tools.validate_args(_BOUNDED, {"rows": ["a"] * 4}) == [
        "`rows` doit contenir au plus 3 élément(s) (4 fourni(s))"
    ]
    assert tools.validate_args(_BOUNDED, {}) == []


def test_an_oversized_array_is_refused_on_its_count_not_item_by_item():
    """Array count bounds short-circuit before item validation to prevent oversized error amplification."""
    errors = tools.validate_args(_BOUNDED, {"rows": ["too-long"] * 500})
    assert errors == ["`rows` doit contenir au plus 3 élément(s) (500 fourni(s))"]
    errors = tools.validate_args(_BOUNDED, {"rows": ["ok", "too-long"]})
    assert errors == ["`rows[1]` doit compter au plus 2 caractères"]


_NESTED = {
    "type": "object",
    "properties": {
        "days": {"type": "integer", "minimum": 1},
        "rows": {"type": "array", "items": {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1},
                           "hours": {"type": "number", "maximum": 24}},
            "required": ["name"],
            "additionalProperties": False,
        }},
        "meta": {"type": "object", "properties": {
            "label": {"type": "string"}}, "required": ["label"]},
    },
    "additionalProperties": False,
}


def test_a_nested_field_is_named_by_its_path_never_bare():
    """Nested item errors report full field paths (e.g. entries[i].field), never bare field names."""
    errors = tools.validate_args(_NESTED, {
        "days": 0,
        "rows": [{"name": "ok"}, {"hours": 30, "extra": 1}, "x"],
        "meta": {},
    })
    assert errors == [
        "`days` doit être >= 1",
        ("`rows[1].extra` n'est pas un paramètre pris en charge "
         "(admis : `hours`, `name`)"),
        "`rows[1].name` est requis",
        "`rows[1].hours` doit être <= 24",
        "`rows[2]` doit être de type object",
        "`meta.label` est requis",
    ]
    assert tools.validate_args(_NESTED, "x") == ["`arguments` doit être de type object"]


@pytest.mark.parametrize(
    "tool, id_key",
    [("set_time_entry_phase_bulk", "time_entry_id"),
     ("set_expense_phase_bulk", "expense_id")],
)
def test_the_bulk_phase_schemas_enforce_the_bounds_they_declare(tool, id_key):
    schema = tools.TOOLS[tool]["input_schema"]
    item = {id_key: "e1", "phase": "PRE"}
    assert tools.validate_args(schema, {"entries": [item]}) == []
    assert tools.validate_args(
        schema, {"entries": [item] * tools.PHASE_BULK_MAX}
    ) == []
    assert tools.validate_args(schema, {"entries": []})
    assert tools.validate_args(
        schema, {"entries": [item] * (tools.PHASE_BULK_MAX + 1)}
    )


# Keywords enforced by _validate_value (description is annotation-only).
_ENFORCED_KEYWORDS = frozenset({
    "type", "properties", "required", "enum", "minimum", "maximum",
    "maxLength", "minLength", "minItems", "maxItems", "items", "anyOf",
    "additionalProperties",
})
_ANNOTATION_KEYWORDS = frozenset({"description"})


def _keyword_form(key: str, value) -> str:
    """Return enforced keyword shape or flagged ignored form."""
    if key == "type":
        # _type_ok accepts unknown type names; probe against a bare object().
        names = value if isinstance(value, (list, tuple)) else [value]
        unknown = [t for t in names if tools._type_ok(t, object())]
        if unknown:
            return f"type={unknown}"
    elif key == "additionalProperties" and not isinstance(value, bool):
        return "additionalProperties=<schema>"
    elif key == "items" and not isinstance(value, dict):
        return f"items=<{type(value).__name__}>"
    return key


def _schema_keywords(schema: dict, where: str, found: set) -> None:
    for key, value in schema.items():
        found.add((_keyword_form(key, value), where))
        if key == "properties":
            for prop_name, sub in value.items():
                _schema_keywords(sub, f"{where}.{prop_name}", found)
        elif key == "items" and isinstance(value, dict):
            _schema_keywords(value, f"{where}[]", found)
        elif key == "anyOf":
            for index, branch in enumerate(value):
                _schema_keywords(branch, f"{where}|{index}", found)


def test_no_schema_declares_a_keyword_the_validator_would_ignore():
    """No schema may declare keywords or forms silently ignored by the validator."""
    from mcp.output_schemas import OUTPUT_SCHEMAS

    found: set = set()
    for name, spec in tools.TOOLS.items():
        _schema_keywords(spec["input_schema"], f"{name}<in>", found)
    for name, schema in OUTPUT_SCHEMAS.items():
        _schema_keywords(schema, f"{name}<out>", found)
    assert {k for k, _ in found} >= {"minItems", "maxItems"}
    unknown = sorted(
        (where, key) for key, where in found
        if key not in _ENFORCED_KEYWORDS | _ANNOTATION_KEYWORDS
    )
    assert not unknown, unknown


@pytest.mark.parametrize("fragment, value, outcome", [
    ({"type": "uuid"}, 12, "accepted"),
    ({"type": ["string", "date"]}, 12, "accepted"),
    ({"type": "object", "additionalProperties": {"type": "integer"}},
     {"x": "not an integer"}, "accepted"),
    ({"type": "array", "items": [{"type": "integer"}]}, ["x"],
     "crashes"),
])
def test_the_keyword_guard_flags_the_forms_the_validator_ignores(
    fragment, value, outcome
):
    """Verify the keyword guard rejects every un-enforced schema fragment."""
    if outcome == "accepted":
        assert tools.validate_args(fragment, value) == []
    else:
        with pytest.raises(AttributeError):
            tools.validate_args(fragment, value)
    found: set = set()
    _schema_keywords(fragment, "probe", found)
    flagged = {k for k, _ in found} - (_ENFORCED_KEYWORDS | _ANNOTATION_KEYWORDS)
    assert flagged, found


# ── Money / date formatting ─────────────────────────────────────────────

def test_format_cents():
    assert tools.format_cents(1234567) == f"12{NBSP}345,67{NBSP}$"
    assert tools.format_cents(0) == f"0,00{NBSP}$"
    assert tools.format_cents(5) == f"0,05{NBSP}$"
    assert tools.format_cents(-250050) == f"-2{NBSP}500,50{NBSP}$"


def test_date_only_fields_never_shift_through_montreal():
    # Midnight-UTC date-only fixture: Montréal conversion would shift to previous day.
    midnight_utc = datetime(2026, 7, 7, 0, 0, tzinfo=UTC)
    assert tools.date_str(midnight_utc) == "2026-07-07"
    assert tools.date_str(datetime(2026, 7, 7)) == "2026-07-07"
    assert tools.date_str(date(2026, 7, 7)) == "2026-07-07"
    assert tools.date_str(None) is None


def test_true_timestamps_render_in_montreal():
    assert tools.iso_mtl(datetime(2026, 7, 7, 12, 0, tzinfo=UTC)) == (
        "2026-07-07T08:00:00-04:00"
    )
    assert tools.iso_mtl(None) is None


def test_tool_result_envelope():
    payload = {"titre": "Réponse déposée", "montant": 1}
    for version in ("2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"):
        result = tools.tool_result(payload, version)
        assert result["isError"] is False
        assert "structuredContent" not in result
        text = result["content"][0]["text"]
        assert "Réponse déposée" in text


def test_tool_result_text_is_compact_json_of_the_structured_content():
    import json

    payload = {
        "entity": {"id": "abc", "titre": "Réponse déposée",
                   "amount_cents": 15000, "amount_display": "150,00 $",
                   "tags": ["a", "b"], "due_date": None},
        "warnings": [],
        "truncated": False,
    }
    result = tools.tool_result(payload, "2025-06-18")
    assert "structuredContent" not in result
    text = result["content"][0]["text"]
    assert "\n" not in text
    assert ": " not in text and ", " not in text
    assert text == json.dumps(payload, ensure_ascii=False,
                              separators=(",", ":"))
    assert json.loads(text) == payload
    assert "Réponse déposée" in text


def test_registry_shape():
    # Single pinned tool count across the suite.
    assert len(tools.TOOLS) == 92
    for name, spec in tools.TOOLS.items():
        schema = spec["input_schema"]
        assert schema["additionalProperties"] is False
        limit = schema.get("properties", {}).get("limit")
        if limit is not None:
            assert limit["maximum"] == 50


# ── Write-tool registry invariants ──────────────────────────────────────

# Shared across annotation tests.
_IDEMPOTENT_WRITES = frozenset({
    "complete_task",
    "set_time_entry_phase_bulk", "set_expense_phase_bulk",
    "update_task", "reopen_task", "update_note", "edit_analyse",
    "update_protocol", "update_protocol_step",
    "decide_rendez_vous", "decide_meeting_transcript",
    "update_document", "move_documents",
    "finalize_upload",
    "update_template",
    "update_invoice", "create_budget_version",
    "set_dossier_status",
    "update_admin_entry",
})


def test_write_tools_set_is_pinned():
    assert tools.WRITE_TOOLS == frozenset({
        "create_note", "append_to_note",
        "create_task", "create_hearing",
        "create_time_entries_bulk", "create_expenses_bulk",
        "complete_dossier", "record_signification",
        "record_prescription_event",
        "complete_task",
        "create_partie", "update_partie",
        "create_dossier", "update_dossier",
        "update_time_entry", "update_expense",
        "import_invoice",
        "set_time_entry_phase_bulk", "set_expense_phase_bulk",
        "record_document_analysis",
        "update_task", "reopen_task", "update_note", "edit_analyse",
        "create_protocol", "update_protocol",
        "add_protocol_step", "update_protocol_step",
        "update_hearing", "create_hearing_series", "decide_rendez_vous",
        "decide_meeting_transcript",
        "update_document", "move_documents", "manage_folder",
        "fill_gabarit", "create_document",
        "begin_upload", "finalize_upload",
        "create_template", "update_template",
        "create_invoice", "update_invoice", "create_budget_version",
        "set_dossier_status", "update_dossier_party",
        "update_partie_mandataire", "record_kyc_status",
        "record_trust_entry", "record_admin_entry", "update_admin_entry",
        "clear_register_entries", "reverse_register_entry",
        "save_courriels",
        "move_courriels",
    })
    assert tools.WRITE_TOOLS <= set(tools.TOOLS)


def test_edit_tools_set_is_pinned():
    """EDIT_TOOLS drives derived destructiveHint and framework edit checks."""
    assert tools.EDIT_TOOLS == frozenset({
        "record_document_analysis",
        "update_partie", "update_dossier",
        "update_time_entry", "update_expense",
        "import_invoice",
        "set_time_entry_phase_bulk", "set_expense_phase_bulk",
        "complete_task",
        "update_task", "reopen_task", "update_note", "edit_analyse",
        "update_protocol", "update_protocol_step", "update_hearing",
        "decide_rendez_vous", "decide_meeting_transcript",
        "update_document", "move_documents", "manage_folder",
        "finalize_upload",
        "update_template",
        "create_invoice", "update_invoice", "create_budget_version",
        "set_dossier_status", "update_dossier_party",
        "update_partie_mandataire", "record_kyc_status",
        "record_trust_entry", "record_admin_entry", "update_admin_entry",
        "clear_register_entries", "reverse_register_entry",
        "move_courriels",
    })
    assert tools.EDIT_TOOLS <= tools.WRITE_TOOLS


def test_annotations_split_both_directions():
    descriptors = {d["name"]: d for d in tools.list_tool_descriptors()}
    assert len(descriptors) == len(tools.TOOLS)
    # idempotentHint is per-tool, not per-family (creators append; no-op edits skip writes).
    idempotent = _IDEMPOTENT_WRITES
    for name, d in descriptors.items():
        ann = d["annotations"]
        assert ann["openWorldHint"] is (name in tools.OUTBOUND_TOOLS), name
        if name in tools.WRITE_TOOLS:
            assert ann["readOnlyHint"] is False
            # destructiveHint is explicit in both directions (MCP defaults True when readOnlyHint=False).
            assert ann["destructiveHint"] is (name in tools.EDIT_TOOLS), name
            assert ann["idempotentHint"] is (name in idempotent), name
        else:
            assert ann["readOnlyHint"] is True
            assert "destructiveHint" not in ann
            assert "idempotentHint" not in ann


def _expected_scope(name: str) -> str:
    if name in tools.WRITE_TOOLS:
        return "athena:write"
    return "athena:read"


def test_required_scope_defaults_to_read_never_write():
    """Writes require athena:write; all reads (including get_admin_ledger) require athena:read."""
    for name in tools.TOOLS:
        assert tools.required_scope(name) == _expected_scope(name), name
    for name in tools.ACCOUNTING_WRITE_TOOLS:
        assert tools.required_scope(name) == "athena:write", name
    assert tools.required_scope("get_admin_ledger") == "athena:read"


def test_list_tool_descriptors_filters_by_scope():
    """list_tool_descriptors filters strictly by each tool's declared scope."""

    def listed(*scopes: str) -> set:
        return {d["name"] for d in tools.list_tool_descriptors(frozenset(scopes))}

    reads = set(tools.TOOLS) - tools.WRITE_TOOLS
    assert "get_admin_ledger" in reads
    assert tools.ACCOUNTING_WRITE_TOOLS <= tools.WRITE_TOOLS
    assert listed("athena:read") == reads
    assert listed("athena:write") == set(tools.WRITE_TOOLS)
    assert listed("athena:read", "athena:write") == set(tools.TOOLS)
    assert listed("athena:read", "athena:comptabilite") == reads
    assert listed("athena:comptabilite") == set()


def test_the_accounting_writes_are_derived_and_pinned():
    """ACCOUNTING_WRITE_TOOLS derives from disclosure.ACCOUNTING and matches the pinned set."""
    from mcp import disclosure

    (family,) = [f for f in disclosure.FAMILIES if f.key == "accounting"]
    assert family.scope == "athena:write"
    assert tools.ACCOUNTING_WRITE_TOOLS == frozenset(family.tools)
    assert tools.ACCOUNTING_WRITE_TOOLS == frozenset({
        "record_trust_entry", "record_admin_entry", "update_admin_entry",
        "clear_register_entries", "reverse_register_entry",
    })
    assert tools.ACCOUNTING_WRITE_TOOLS <= tools.WRITE_TOOLS
    for name in tools.ACCOUNTING_WRITE_TOOLS:
        assert tools.TOOLS[name].get("scope") == "athena:write", name
        assert tools.TOOLS[name].get("idempotency") == tools.IDEMPOTENCY_REQUIRED, name
    assert "get_admin_ledger" not in tools.WRITE_TOOLS
    assert tools.TOOLS["get_admin_ledger"].get("scope", "athena:read") == "athena:read"


def test_write_schemas_are_bounded_and_track_the_model():
    from models import note as note_model

    assert (
        tools.TOOLS["create_note"]["input_schema"]["properties"]["category"]["enum"]
        == list(note_model.VALID_CATEGORIES)
    )
    for name in ("create_note", "append_to_note"):
        content = tools.TOOLS[name]["input_schema"]["properties"]["content"]
        assert content["maxLength"] < note_model.CONTENT_MAX_LENGTH
        assert content["minLength"] == 1
    create_props = tools.TOOLS["create_note"]["input_schema"]["properties"]
    for forbidden in ("id", "vjournal_uid", "created_at", "etag"):
        assert forbidden not in create_props


def test_every_write_tool_carries_the_write_protocol():
    """Every write tool requires athena:write, declares idempotency_key, forbids dry_run, and strips identity fields."""
    for name in tools.WRITE_TOOLS:
        schema = tools.TOOLS[name]["input_schema"]
        props = schema["properties"]
        assert tools.TOOLS[name].get("scope") == "athena:write", name
        assert "dry_run" not in props, name
        assert schema.get("additionalProperties") is False, name
        assert "idempotency_key" in props, name
        assert props["idempotency_key"]["minLength"] >= 8, name
        for forbidden in ("id", "etag", "created_at", "updated_at"):
            assert forbidden not in props, (name, forbidden)


def test_a_write_tool_refuses_a_dry_run_argument():
    """validate_args refuses legacy dry_run rather than silently executing a write."""
    for name in sorted(tools.WRITE_TOOLS):
        schema = tools.TOOLS[name]["input_schema"]
        errors = tools.validate_args(schema, {"dry_run": True})
        assert any("dry_run" in e for e in errors), name


def test_min_length_rejects_whitespace_only():
    schema = tools.TOOLS["create_note"]["input_schema"]
    errors = tools.validate_args(
        schema, {"dossier_id": "d1", "title": "   ", "content": "x"}
    )
    assert errors and "title" in errors[0]


def test_validate_args_blocks_id_injection():
    schema = tools.TOOLS["create_note"]["input_schema"]
    errors = tools.validate_args(
        schema,
        {"dossier_id": "d1", "title": "T", "content": "C", "id": "existing-note"},
    )
    assert any("`id` n'est pas un paramètre pris en charge" in e for e in errors)


# ── Handler helpers ─────────────────────────────────────────────────────

def _task(status="à_faire", due=None, tid="t1"):
    return {"id": tid, "title": "Préparer requête", "status": status,
            "priority": "haute", "category": "rédaction", "due_date": due,
            "dossier_id": "d1", "dossier_file_number": "2026-001",
            "dossier_title": "Tremblay c. Lavoie"}


# ── get_agenda ──────────────────────────────────────────────────────────

def test_get_agenda_filters_cancelled_and_formats_money(monkeypatch):
    calls = {}
    hearing = {"id": "h1", "title": "Audience", "status": "confirmée",
               "all_day": False,
               "start_datetime": datetime(2026, 7, 8, 18, 0, tzinfo=UTC),
               "end_datetime": datetime(2026, 7, 8, 19, 0, tzinfo=UTC)}
    cancelled = {**hearing, "id": "h2", "status": "annulée"}

    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=100: [hearing, cancelled])
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: calls.setdefault("cutoff", cutoff) and [] or [])
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 7)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 12.5, "amount": 312500})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total",
                        lambda: 1234567)

    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 0})
    _freeze_mtl_today(monkeypatch, date(2026, 7, 8))
    payload = handlers.get_agenda({"days_ahead": 7})
    assert [h["id"] for h in payload["hearings"]] == ["h1"]
    assert payload["hearings"][0]["start"] == "2026-07-08T14:00:00-04:00"
    assert payload["stats"]["open_dossiers"] == 7
    assert payload["stats"]["unbilled_cents"] == 312500
    assert payload["stats"]["unbilled_display"] == f"3{NBSP}125,00{NBSP}$"
    assert payload["stats"]["outstanding_display"] == f"12{NBSP}345,67{NBSP}$"
    assert payload["window"]["days_ahead"] == 7


def test_get_agenda_marks_overdue_tasks(monkeypatch):
    # Freeze today_mtl to a fixed date so 00:00-04:00 UTC runs match Montréal day.
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    past = datetime(2026, 7, 28, tzinfo=UTC)
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=100: [])
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: [_task(due=past)])
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: [
                            {"id": "s1", "title": "Dépôt", "status": "à_venir",
                             "deadline_date": past, "_protocol_id": "p1",
                             "_protocol_title": "Protocole", "_dossier_file_number": "2026-001"}])
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 0)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 0.0, "amount": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total", lambda: 0)

    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 0})
    payload = handlers.get_agenda({})
    assert payload["urgent_tasks"][0]["is_overdue"] is True
    step = payload["urgent_protocol_steps"][0]
    assert step["is_overdue"] is True
    assert step["protocol_title"] == "Protocole"


def test_get_agenda_prescription_alert_last_action_semantics(monkeypatch):
    """last_action_date is inclusive: business-day deadlines stay as-is; weekend deadlines pull earlier."""
    monday = datetime(2026, 9, 21, tzinfo=UTC)
    saturday = datetime(2026, 9, 26, tzinfo=UTC)
    droit = datetime(2023, 9, 21, tzinfo=UTC)
    alerts = [
        {"id": "d1", "file_number": "2026-030", "title": "Marchand c. Gélinas",
         "prescription_date": monday, "droit_action_date": droit,
         "prescription_notes": ""},
        {"id": "d2", "file_number": "2026-031", "title": "X c. Y",
         "prescription_date": saturday, "prescription_notes": ""},
    ]
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=100: [])
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: alerts)
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 0)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 0.0, "amount": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total", lambda: 0)

    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 0})
    rows = handlers.get_agenda({})["prescription_alerts"]
    on_business_day, on_weekend = rows[0], rows[1]

    assert on_business_day["last_action_date"] == "2026-09-21"
    assert on_business_day["last_action_differs"] is False
    assert on_business_day["droit_action_date"] == "2023-09-21"

    assert on_weekend["last_action_date"] == "2026-09-25"
    assert on_weekend["last_action_differs"] is True
    assert on_weekend["droit_action_date"] is None


def test_get_agenda_prescription_ending_on_26_december(monkeypatch):
    """Civil prescription on 26 Dec is a working day (art. 2879 C.c.Q.), while filing deadline pulls back under art. 82 C.p.c."""
    alerts = [{"id": "d1", "file_number": "2025-050", "title": "A c. B",
               "prescription_date": datetime(2025, 12, 26, tzinfo=UTC),
               "prescription_notes": ""}]
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=100: [])
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: alerts)
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 0)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 0.0, "amount": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total", lambda: 0)
    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 0})
    _freeze_mtl_today(monkeypatch, date(2025, 12, 22))

    row = handlers.get_agenda({})["prescription_alerts"][0]
    assert row["prescription_date"] == "2025-12-26"
    assert row["days_remaining"] == 4
    assert row["last_action_date"] == "2025-12-24"
    assert row["last_action_differs"] is True


# ── list_dossiers / get_dossier ─────────────────────────────────────────

def _dossier(did="d1", fn="2026-001", title="Tremblay c. Lavoie"):
    return {"id": did, "file_number": fn, "title": title, "status": "actif",
            "domaine": "REC", "action": "REC-01",
            "action_precision": "factures 2024-03",
            "mandate_type": "judiciaire",
            "role": "demandeur",
            "tribunal": "Cour supérieure", "court_file_number": "500-05-123456-241",
            "opened_date": datetime(2026, 1, 5, tzinfo=UTC),
            "prescription_date": None, "hourly_rate": 25000, "flat_fee": None,
            "date_avis": datetime(2026, 8, 3, tzinfo=UTC),
            "prise_action_date": datetime(2026, 9, 15, tzinfo=UTC),
            "clients": [{"id": "p1", "name": "Jean Tremblay"}],
            "opposing_parties": [{"id": "p2", "name": "Marc Lavoie"}]}


def test_list_dossiers_query_and_truncation(monkeypatch):
    rows = [_dossier(f"d{i}", f"2026-{i:03d}") for i in range(30)]
    monkeypatch.setattr(
        handlers.dossier_model, "list_dossiers_page",
        lambda status_filter=None, limit=200, cursor=None: (rows, None))
    payload = handlers.list_dossiers({"query": "2026-0", "limit": 10})
    assert payload["count"] == 10
    assert payload["truncated"] is True
    assert payload["items"][0]["opened_date"] == "2026-01-05"
    assert payload["items"][0]["clients"] == ["Jean Tremblay"]


def test_get_dossier_requires_exactly_one_selector():
    with pytest.raises(tools.ToolArgumentError):
        handlers.get_dossier({})
    with pytest.raises(tools.ToolArgumentError):
        handlers.get_dossier({"dossier_id": "x", "file_number": "y"})


def test_get_dossier_not_found_is_data_not_error(monkeypatch):
    _stub_dossier_reads(monkeypatch, lambda i: None)
    payload = handlers.get_dossier({"dossier_id": "missing"})
    assert payload["found"] is False


def test_get_dossier_composes_summaries(monkeypatch):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _dossier())
    monkeypatch.setattr(handlers.task_model, "get_task_summary",
                        lambda d, today=None: {"total": 3, "active": 2,
                                               "completed": 1, "overdue": 0})
    monkeypatch.setattr(handlers.hearing_model, "get_hearing_summary",
                        lambda d: {"total": 1, "upcoming": 1, "past": 0})
    monkeypatch.setattr(handlers.note_model, "get_notes_summary", lambda d: {"total": 4})
    monkeypatch.setattr(handlers.document_model, "get_document_summary",
                        lambda d: {"total": 2, "total_size": 1024, "total_size_formatted": "1.0 Ko"})
    monkeypatch.setattr(handlers.time_entry_model, "get_time_summary",
                        lambda d: {"total_hours": 10.0, "total_billable_amount": 250000,
                                   "unbilled_hours": 4.0, "unbilled_amount": 100000})
    monkeypatch.setattr(handlers.expense_model, "get_expense_summary",
                        lambda d: {"total_expenses": 5000, "unbilled_expenses": 5000})
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_summary",
                        lambda d: {"count": 1, "total_invoiced": 150000,
                                   "total_paid": 0, "total_outstanding": 150000})
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_summary",
                        lambda d, today=None: {"has_protocol": False,
                                               "has_history": False, "total": 0,
                                               "completed": 0, "overdue": 0,
                                               "upcoming": 0})

    payload = handlers.get_dossier({"dossier_id": "d1"})
    assert payload["found"] is True
    assert payload["dossier"]["hourly_rate_display"] == f"250,00{NBSP}$"
    assert payload["dossier"]["mandate_type"] == "judiciaire"
    assert "notes" not in payload["dossier"]
    assert "internal_notes" not in payload["dossier"]
    from utils import taxonomie
    d = payload["dossier"]
    assert d["domaine"] == "REC"
    assert d["domaine_label"] == taxonomie.DOMAINE_LABELS["REC"]
    assert d["action"] == "REC-01"
    assert d["action_label"] == taxonomie.action_label("REC-01")
    assert d["action_precision"] == "factures 2024-03"
    src = taxonomie.ACTIONS["REC-01"]
    assert d["delai"] == src.delai
    assert d["delai_types"] == list(src.delai_types) == ["PE"]
    assert d["delai_types_label"] == taxonomie.delai_types_label("REC-01")
    assert d["a_valider"] == src.a_valider is False
    assert d["delai_point_depart"] == src.point_depart
    assert d["ref_delai"] == src.ref_delai
    assert d["ref_fondement"] == src.ref_fondement
    assert d["avis"] == []
    assert "delai_type" not in d
    assert "action_references" not in d
    # date_avis and prise d'action are date-only (UTC midnight).
    assert d["date_avis"] == "2026-08-03"
    assert d["prise_action_date"] == "2026-09-15"
    assert "matter_type" not in d
    assert "objet" not in d
    summaries = payload["summaries"]
    assert summaries["time"]["unbilled_display"] == f"1{NBSP}000,00{NBSP}$"
    assert summaries["invoices"]["total_outstanding_cents"] == 150000
    assert summaries["protocol"]["has_protocol"] is False


def _blank_summaries(monkeypatch):
    monkeypatch.setattr(handlers.hearing_model, "get_hearing_summary", lambda d: {})
    monkeypatch.setattr(handlers.note_model, "get_notes_summary", lambda d: {})
    monkeypatch.setattr(handlers.document_model, "get_document_summary", lambda d: {})
    monkeypatch.setattr(handlers.time_entry_model, "get_time_summary", lambda d: {})
    monkeypatch.setattr(handlers.expense_model, "get_expense_summary", lambda d: {})
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_summary", lambda d: {})
    monkeypatch.setattr(handlers.task_model, "get_task_summary",
                        lambda d, today=None: {})
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_summary",
                        lambda d, today=None: {})


def test_get_dossier_by_file_number(monkeypatch):
    monkeypatch.setattr(handlers.dossier_model, "get_dossier_by_file_number",
                        lambda fn: _dossier() if fn == "2026-001" else None)
    _stub_dossier_reads(monkeypatch,
                        lambda i: _dossier() if i == "d1" else None)
    monkeypatch.setattr(handlers.task_model, "get_task_summary",
                        lambda d, today=None: {})
    monkeypatch.setattr(handlers.hearing_model, "get_hearing_summary", lambda d: {})
    monkeypatch.setattr(handlers.note_model, "get_notes_summary", lambda d: {})
    monkeypatch.setattr(handlers.document_model, "get_document_summary", lambda d: {})
    monkeypatch.setattr(handlers.time_entry_model, "get_time_summary", lambda d: {})
    monkeypatch.setattr(handlers.expense_model, "get_expense_summary", lambda d: {})
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_summary", lambda d: {})
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_summary",
                        lambda d, today=None: {})

    payload = handlers.get_dossier({"file_number": "2026-001"})
    assert payload["found"] is True


def test_get_dossier_by_file_number_reaches_past_the_newest_window(monkeypatch):
    """get_dossier by file_number runs a keyed query across all records rather than scanning the newest window."""
    old = _dossier(did="d-old", fn="2014-007")

    def _paged_must_not_run(**kw):
        raise AssertionError(
            "the file_number lookup must be a keyed query, never a page scan"
        )

    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page",
                        _paged_must_not_run)
    monkeypatch.setattr(handlers.dossier_model, "get_dossier_by_file_number",
                        lambda fn: old if fn == "2014-007" else None)
    _blank_summaries(monkeypatch)

    payload = handlers.get_dossier({"file_number": "2014-007"})
    assert payload["found"] is True
    assert payload["dossier"]["id"] == "d-old"


def test_get_dossier_by_file_number_fails_closed_on_a_read_error(monkeypatch):
    """File-number lookup fails closed on read errors so outages never trigger duplicate dossier creation."""
    def _raises(fn):
        raise RuntimeError("firestore unavailable")

    monkeypatch.setattr(handlers.dossier_model, "get_dossier_by_file_number",
                        _raises)
    with pytest.raises(RuntimeError):
        handlers.get_dossier({"file_number": "2014-007"})


# ── list_tasks ──────────────────────────────────────────────────────────

def test_list_tasks_default_hides_completed(monkeypatch):
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda dossier_id=None, status_filter=None:
                        [_task(), _task(status="terminée", tid="t2"),
                         _task(status="annulée", tid="t3")])
    payload = handlers.list_tasks({})
    assert [t["id"] for t in payload["items"]] == ["t1"]

    payload = handlers.list_tasks({"include_completed": True})
    assert payload["count"] == 3


def test_list_tasks_due_date_is_date_only(monkeypatch):
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda dossier_id=None, status_filter=None:
                        [_task(due=datetime(2026, 7, 10, 0, 0, tzinfo=UTC))])
    payload = handlers.list_tasks({})
    assert payload["items"][0]["due_date"] == "2026-07-10"


# ── list_hearings ───────────────────────────────────────────────────────

def test_list_hearings_validates_dates(monkeypatch):
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=200: [])
    with pytest.raises(tools.ToolArgumentError):
        handlers.list_hearings({"date_from": "07/10/2026"})
    with pytest.raises(tools.ToolArgumentError):
        handlers.list_hearings({"date_from": "2026-07-10", "date_to": "2026-07-01"})
    with pytest.raises(tools.ToolArgumentError):
        handlers.list_hearings({"date_from": "2024-01-01", "date_to": "2026-01-01"})


def test_list_hearings_dossier_filter(monkeypatch):
    h1 = {"id": "h1", "dossier_id": "d1", "all_day": False,
          "start_datetime": datetime(2026, 7, 8, 14, 0, tzinfo=UTC)}
    h2 = {"id": "h2", "dossier_id": "d2", "all_day": False,
          "start_datetime": datetime(2026, 7, 9, 14, 0, tzinfo=UTC)}
    captured = {}

    def fake_range(a, b, limit=200):
        captured["from"], captured["to"] = a, b
        return [h1, h2]

    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range", fake_range)
    payload = handlers.list_hearings(
        {"date_from": "2026-07-01", "date_to": "2026-07-31", "dossier_id": "d2"}
    )
    assert [h["id"] for h in payload["items"]] == ["h2"]
    assert captured["from"] == datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
    # +30 h window past date_to UTC midnight avoids clipping Montréal evening hearings.
    assert captured["to"] == datetime(2026, 8, 1, 6, 0, tzinfo=UTC)


def test_list_hearings_montreal_evening_boundaries(monkeypatch):
    included = {"id": "in", "all_day": False,
                "start_datetime": datetime(2026, 7, 9, 2, 0, tzinfo=UTC)}
    excluded = {"id": "out", "all_day": False,
                "start_datetime": datetime(2026, 7, 1, 1, 0, tzinfo=UTC)}
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=200: [included, excluded])
    payload = handlers.list_hearings(
        {"date_from": "2026-07-01", "date_to": "2026-07-08"}
    )
    assert [h["id"] for h in payload["items"]] == ["in"]


def test_list_hearings_all_day_uses_date_only(monkeypatch):
    h = {"id": "h1", "all_day": True,
         "start_datetime": datetime(2026, 7, 8, 0, 0, tzinfo=UTC),
         "end_datetime": datetime(2026, 7, 8, 0, 0, tzinfo=UTC)}
    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=200: [h])
    payload = handlers.list_hearings({"date_from": "2026-07-01"})
    assert payload["items"][0]["start"] == "2026-07-08"


# ── notes ───────────────────────────────────────────────────────────────

def test_list_notes_preview_is_truncated_plain_text(monkeypatch):
    long_content = "x" * 500
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda dossier_id=None, **kw: [{"id": "n1", "title": "T",
                                                        "category": "appel", "pinned": True,
                                                        "content": long_content}])
    payload = handlers.list_notes({"dossier_id": "d1"})
    assert len(payload["items"][0]["content_preview"]) == 280
    assert "content" not in payload["items"][0]


def test_list_notes_passes_query_and_category_to_the_model(monkeypatch):
    """category + query pass through while keeping include_analyse=True."""
    captured = {}

    def _list(**kw):
        captured.update(kw)
        return []

    monkeypatch.setattr(handlers.note_model, "list_notes", _list)
    handlers.list_notes({"dossier_id": "d1", "query": "Olivares",
                         "category": "stratégie"})
    assert captured["search"] == "Olivares"
    assert captured["category"] == "stratégie"
    assert captured["include_analyse"] is True

    captured.clear()
    handlers.list_notes({"query": "veille"})
    assert captured["search"] == "veille"
    assert captured["include_analyse"] is True


def test_list_notes_pinned_is_a_select_filter(monkeypatch):
    """pinned selects matching notes rather than reordering via pinned_first."""
    notes = [
        {"id": "n1", "dossier_id": "d1", "pinned": True, "content": "a",
         "created_at": datetime(2026, 7, 10, 12, 0, tzinfo=UTC)},
        {"id": "n2", "dossier_id": "d1", "pinned": False, "content": "b",
         "created_at": datetime(2026, 7, 20, 12, 0, tzinfo=UTC)},
    ]
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(notes))
    only_pinned = handlers.list_notes({"dossier_id": "d1", "pinned": True})
    assert [i["id"] for i in only_pinned["items"]] == ["n1"]
    only_unpinned = handlers.list_notes({"dossier_id": "d1", "pinned": False})
    assert [i["id"] for i in only_unpinned["items"]] == ["n2"]


def test_list_notes_date_window_is_montreal_calendar(monkeypatch):
    """created_at filtering evaluates in America/Montreal calendar days rather than UTC."""
    notes = [
        {"id": "late-evening", "dossier_id": "d1", "content": "a",
         "created_at": datetime(2026, 7, 16, 1, 30, tzinfo=UTC)},
        {"id": "next-day", "dossier_id": "d1", "content": "b",
         "created_at": datetime(2026, 7, 16, 15, 0, tzinfo=UTC)},
    ]
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(notes))
    payload = handlers.list_notes(
        {"dossier_id": "d1", "date_from": "2026-07-15",
         "date_to": "2026-07-15"}
    )
    assert [i["id"] for i in payload["items"]] == ["late-evening"]


def test_list_dossiers_query_matches_the_sommaire(monkeypatch):
    rows = [
        _dossier(did="d1", fn="2026-001"),
        {**_dossier(did="d2", fn="2026-002", title="Succession Untel"),
         "sommaire": "Litige successoral entre les héritiers."},
    ]
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page",
                        lambda **kw: (rows, None))
    payload = handlers.list_dossiers({"query": "successoral"})
    assert [i["id"] for i in payload["items"]] == ["d2"]


def test_list_dossiers_pagination_cursor_round_trip(monkeypatch):
    """Pagination next_cursor encodes the last returned row so nothing between limit and window is skipped."""
    from pagination import decode_cursor
    captured = {}

    def _page(status_filter=None, limit=200, cursor=None):
        captured["cursor_in"] = cursor
        return ([_dossier(did=f"d{i}", fn=f"2026-{i:03d}")
                 | {"opened_date": datetime(2026, 7, i + 1, tzinfo=UTC)}
                 for i in range(3)], None)

    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page", _page)
    payload = handlers.list_dossiers({"limit": 2})
    assert captured["cursor_in"] is None
    assert payload["count"] == 2
    assert payload["truncated"] is True
    values = decode_cursor(payload["next_cursor"])
    assert values[1] == "d1"

    handlers.list_dossiers({"limit": 2, "cursor": payload["next_cursor"]})
    assert captured["cursor_in"] == payload["next_cursor"]

    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page",
                        lambda **kw: ([_dossier()], None))
    final = handlers.list_dossiers({"limit": 2})
    assert final["next_cursor"] is None
    assert final["truncated"] is False


def test_offset_pages_the_materialized_tools(monkeypatch):
    tasks = [{"id": f"t{i}", "title": f"T{i}", "status": "à_faire"}
             for i in range(5)]
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda **kw: list(tasks))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk",
                        lambda ids: {})
    first = handlers.list_tasks({"limit": 2})
    assert [i["id"] for i in first["items"]] == ["t0", "t1"]
    assert first["next_offset"] == 2
    second = handlers.list_tasks({"limit": 2, "offset": first["next_offset"]})
    assert [i["id"] for i in second["items"]] == ["t2", "t3"]
    last = handlers.list_tasks({"limit": 2, "offset": 4})
    assert [i["id"] for i in last["items"]] == ["t4"]
    assert last["truncated"] is False
    assert "next_offset" not in last


def test_list_trust_transactions_newest_first(monkeypatch):
    """list_trust_transactions returns newest-first (indexed DESC for bare account_id, Python-sorted otherwise)."""
    monkeypatch.setattr(
        handlers.trust_model, "list_transactions_page",
        lambda account_id, cursor=None, limit=25: (
            [{"id": "t3", "sequence": 3, "amount": 100},
             {"id": "t2", "sequence": 2, "amount": 100}], "cur"),
    )
    payload = handlers.list_trust_transactions({"account_id": "a1", "limit": 2})
    assert [t["sequence"] for t in payload["transactions"]] == [3, 2]
    assert payload["truncated"] is True

    monkeypatch.setattr(
        handlers.trust_model, "list_transactions",
        lambda **kw: [{"id": "t1", "sequence": 1, "amount": 100,
                       "account_id": "a1", "status": "compensée"},
                      {"id": "t2", "sequence": 2, "amount": 100,
                       "account_id": "a1", "status": "compensée"}],
    )
    payload = handlers.list_trust_transactions(
        {"account_id": "a1", "status": "compensée", "limit": 25}
    )
    assert [t["sequence"] for t in payload["transactions"]] == [2, 1]


def test_dossier_labels_are_freshened_from_the_live_dossier(monkeypatch):
    """Row labels refresh from live dossiers in one batched read, falling back to stored snapshots on failure."""
    stale = {"id": "t1", "title": "Produire la proposition",
             "status": "à_faire", "dossier_id": "d-old",
             "dossier_file_number": "250701",
             "dossier_title": "Dolores Pepin c. 9313-5630 Québec Inc."}
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda **kw: [dict(stale)])
    captured_ids = {}

    def _bulk(ids):
        captured_ids["ids"] = list(ids)
        return {"d-old": {"id": "d-old", "file_number": "2026-012",
                          "title": "9313-5630 Québec Inc. c. Dolores Pepin"}}

    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", _bulk)
    row = handlers.list_tasks({})["items"][0]
    assert captured_ids["ids"] == ["d-old"]
    assert row["dossier_file_number"] == "2026-012"
    assert row["dossier_title"] == "9313-5630 Québec Inc. c. Dolores Pepin"

    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk",
                        lambda ids: {})
    row = handlers.list_tasks({})["items"][0]
    assert row["dossier_file_number"] == "250701"


def test_rows_carry_timestamps_and_updated_since_filters(monkeypatch):
    """Materialized rows expose created_at/updated_at; updated_since parses YYYY-MM-DD in Montreal time."""
    old = {"id": "t-old", "title": "Vieille", "status": "à_faire",
           "created_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
           "updated_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC)}
    fresh = {"id": "t-new", "title": "Récente", "status": "à_faire",
             "created_at": datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
             "updated_at": datetime(2026, 7, 29, 12, 0, tzinfo=UTC)}
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda **kw: [old, fresh])
    everything = handlers.list_tasks({})
    assert everything["items"][0]["updated_at"] is not None
    assert everything["items"][0]["created_at"] is not None

    recent = handlers.list_tasks({"updated_since": "2026-07-01"})
    assert [i["id"] for i in recent["items"]] == ["t-new"]

    legacy = {"id": "t-legacy", "title": "Héritée", "status": "à_faire"}
    monkeypatch.setattr(handlers.task_model, "list_tasks",
                        lambda **kw: [legacy])
    assert handlers.list_tasks({"updated_since": "2020-01-01"})["items"] == []
    row = handlers.list_tasks({})["items"][0]
    assert row["created_at"] is None and row["updated_at"] is None


def test_get_note_found_and_not_found(monkeypatch):
    monkeypatch.setattr(handlers.note_model, "get_note", lambda i: None)
    monkeypatch.setattr(handlers.note_model, "get_note_strict", lambda i: None)
    assert handlers.get_note({"note_id": "n9"})["found"] is False

    monkeypatch.setattr(handlers.note_model, "get_note",
                        lambda i: {"id": "n1", "content": "# Markdown brut"})
    monkeypatch.setattr(handlers.note_model, "get_note_strict",
                        lambda i: {"id": "n1", "content": "# Markdown brut"})
    payload = handlers.get_note({"note_id": "n1"})
    assert payload["note"]["content"] == "# Markdown brut"


# ── documents ───────────────────────────────────────────────────────────

def test_list_documents_metadata_only_and_folder_sentinel(monkeypatch):
    captured = {}

    def fake_list(**kwargs):
        captured.update(kwargs)
        return [{"id": "doc1", "display_name": "Requête.pdf",
                 "category": "procédure", "file_type": "application/pdf",
                 "file_size": 2048, "version": 1, "folder_id": None,
                 "storage_path": "users/u/dossiers/d/doc1/req.pdf"}]

    monkeypatch.setattr(handlers.document_model, "list_documents", fake_list)
    payload = handlers.list_documents({"dossier_id": "d1"})
    assert "folder_id" not in captured
    item = payload["items"][0]
    assert item["file_size_display"] == "2.0 Ko"
    assert "storage_path" not in item
    assert "signed_url" not in item


def test_list_documents_resolves_folder_path_per_row(monkeypatch):
    """list_documents resolves folder paths via one strict list_dossier_folders query per request."""
    tree = [{"id": "f1", "name": "Procédures", "parent_folder_id": None},
            {"id": "f2", "name": "Significations", "parent_folder_id": "f1"}]
    docs = [
        {"id": "doc1", "display_name": "PV Solo.pdf", "folder_id": "f2",
         "document_date": datetime(2026, 7, 15, tzinfo=UTC),
         "created_at": datetime(2026, 7, 25, 14, 0, tzinfo=UTC)},
        {"id": "doc2", "display_name": "Racine.pdf", "folder_id": None},
    ]
    monkeypatch.setattr(handlers.document_model, "list_documents",
                        lambda **kw: list(docs))
    monkeypatch.setattr(handlers.folder_model, "list_dossier_folders",
                        lambda d: tree)
    payload = handlers.list_documents({"dossier_id": "d1"})
    by_id = {i["id"]: i for i in payload["items"]}
    assert by_id["doc1"]["folder_path"] == "Procédures / Significations"
    assert by_id["doc2"]["folder_path"] == ""
    assert by_id["doc1"]["document_date"] == "2026-07-15"
    assert by_id["doc2"]["document_date"] is None


def test_list_documents_date_window_uses_the_effective_date(monkeypatch):
    """Date filtering uses document_date when present, falling back to upload date."""
    docs = [
        {"id": "dated", "folder_id": None,
         "document_date": datetime(2026, 7, 15, tzinfo=UTC),
         "created_at": datetime(2026, 7, 25, 14, 0, tzinfo=UTC)},
        {"id": "undated", "folder_id": None,
         "created_at": datetime(2026, 7, 25, 14, 0, tzinfo=UTC)},
    ]
    monkeypatch.setattr(handlers.document_model, "list_documents",
                        lambda **kw: list(docs))
    monkeypatch.setattr(handlers.folder_model, "list_dossier_folders", lambda d: [])
    on_the_15th = handlers.list_documents(
        {"dossier_id": "d1", "date_from": "2026-07-15",
         "date_to": "2026-07-15"}
    )
    assert [i["id"] for i in on_the_15th["items"]] == ["dated"]
    on_the_25th = handlers.list_documents(
        {"dossier_id": "d1", "date_from": "2026-07-25",
         "date_to": "2026-07-25"}
    )
    assert [i["id"] for i in on_the_25th["items"]] == ["undated"]


# ── parties ─────────────────────────────────────────────────────────────

def test_get_partie_card_with_dossier_relations(monkeypatch):
    partie = {"id": "p1", "type": "individual", "contact_role": "client",
              "first_name": "Jean", "last_name": "Tremblay",
              "phone_cell": "+15145551234", "identity_verified": "vérifié",
              "identity_verified_date": datetime(2026, 6, 1, 12, 0, tzinfo=UTC)}
    monkeypatch.setattr(handlers.partie_model, "get_partie", lambda i: partie)
    monkeypatch.setattr(handlers.partie_model, "get_partie_strict", lambda i: partie)
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_for_partie",
                        lambda i: [{"id": "d1", "file_number": "2026-001",
                                    "title": "T c. L", "status": "actif",
                                    "client_ids": ["p1"], "opposing_party_ids": []}])
    payload = handlers.get_partie({"partie_id": "p1"})
    card = payload["partie"]
    assert card["display_name"] == "Jean Tremblay"
    assert card["phone_cell"] == "+15145551234"
    assert "(514)" in card["phone_cell_display"]
    assert payload["dossiers"][0]["relation"] == "client"


def test_list_parties_summary_rows(monkeypatch):
    monkeypatch.setattr(handlers.partie_model, "list_parties",
                        lambda type_filter=None, role_filter=None, search=None:
                        [{"id": "p1", "type": "organization",
                          "organization_name": "9123-4567 Québec inc.",
                          "contact_role": "partie_adverse", "address_city": "Montréal"}])
    payload = handlers.list_parties({"contact_role": "partie_adverse"})
    row = payload["items"][0]
    assert row["display_name"] == "9123-4567 Québec inc."
    assert row["is_organization"] is True
    assert row["city"] == "Montréal"


# ── billing ─────────────────────────────────────────────────────────────

def test_billing_snapshot_global(monkeypatch):
    invoices = [
        {"id": "i1", "status": "envoyée", "total": 100000, "amount_due": 100000,
         "invoice_number": "2026-F001", "date": datetime(2026, 6, 1, tzinfo=UTC)},
        {"id": "i2", "status": "payée", "total": 50000, "amount_due": 0},
        {"id": "i3", "status": "en_retard", "total": 200000, "amount_due": 200000},
    ]
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 3.5, "amount": 87500})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total",
                        lambda: 300000)
    monkeypatch.setattr(handlers.invoice_model, "list_invoices",
                        lambda **kw: invoices)
    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 77434})
    unbilled_time = [
        {"id": "e1", "dossier_id": "d1", "dossier_file_number": "2026-018",
         "dossier_title": "Gaudreau c. Bossé", "billable": True,
         "invoiced": False, "hours": 2.0, "amount": 50000},
        {"id": "e2", "dossier_id": "d1", "dossier_file_number": "2026-018",
         "dossier_title": "Gaudreau c. Bossé", "billable": False,
         "invoiced": False, "hours": 9.0, "amount": 0},
        {"id": "e3", "dossier_id": "d2", "dossier_file_number": "2026-027",
         "dossier_title": "Hraki c. Solo", "billable": True,
         "invoiced": False, "hours": 1.5, "amount": 37500},
    ]
    unbilled_exp = [
        {"id": "x1", "dossier_id": "d1", "dossier_file_number": "2026-018",
         "dossier_title": "Gaudreau c. Bossé", "amount": 57495},
        {"id": "x2", "dossier_id": "d2", "dossier_file_number": "2026-027",
         "dossier_title": "Hraki c. Solo", "amount": 19939},
    ]
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        lambda **kw: (unbilled_time, None))
    monkeypatch.setattr(handlers.expense_model, "list_expenses_page",
                        lambda **kw: (unbilled_exp, None))
    payload = handlers.get_billing_snapshot({})
    assert payload["scope"] == "global"
    assert {i["id"] for i in payload["outstanding_invoices"]} == {"i1", "i3"}
    assert payload["outstanding_invoices"][0]["date"] == "2026-06-01"
    assert payload["outstanding_display"] == f"3{NBSP}000,00{NBSP}$"
    assert payload["unbilled_expenses_cents"] == 77434
    assert [b["file_number"] for b in payload["by_dossier"]] == [
        "2026-027", "2026-018"
    ]
    d1 = payload["by_dossier"][1]
    assert d1["unbilled_hours"] == 2.0
    assert d1["unbilled_fees_cents"] == 50000
    assert d1["unbilled_expenses_cents"] == 57495
    assert payload["by_dossier_truncated"] is False


def test_list_time_entries_shows_invoiced_rows(monkeypatch):
    rows = [
        {"id": "e1", "dossier_id": "d1", "dossier_file_number": "2026-027",
         "dossier_title": "Hraki c. Solo",
         "date": datetime(2026, 7, 20, tzinfo=UTC),
         "description": "Rédaction de la demande", "hours": 3.5,
         "rate": 30000, "amount": 105000, "billable": True,
         "invoiced": True, "invoice_id": "inv-9"},
        {"id": "e2", "dossier_id": "d1", "dossier_file_number": "2026-027",
         "dossier_title": "Hraki c. Solo",
         "date": datetime(2026, 7, 22, tzinfo=UTC),
         "description": "Appel du client", "hours": 0.5,
         "rate": 30000, "amount": 15000, "billable": True,
         "invoiced": False},
    ]
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        lambda **kw: (rows, None))
    payload = handlers.list_time_entries({"dossier_id": "d1"})
    assert payload["count"] == 2
    assert payload["items"][0]["invoiced"] is True
    assert payload["items"][0]["invoice_id"] == "inv-9"
    assert payload["items"][0]["date"] == "2026-07-20"
    assert payload["items"][0]["amount_display"] == f"1{NBSP}050,00{NBSP}$"
    assert payload["items"][1]["invoice_id"] is None
    assert payload["truncated"] is False


def test_the_two_billing_lists_read_back_the_phase(monkeypatch):
    """Billing list rows expose phase and sous_phase classification."""
    monkeypatch.setattr(
        handlers.time_entry_model, "list_time_entries_page",
        lambda **kw: ([{
            "id": "e1", "dossier_id": "d1",
            "date": datetime(2026, 7, 20, tzinfo=UTC),
            "description": "Rédaction", "hours": 1.5, "rate": 30000,
            "amount": 45000, "billable": True,
            "phase": "CTS", "sous_phase": "CTS-02", "created_via": "mcp",
        }], None))
    monkeypatch.setattr(
        handlers.expense_model, "list_expenses_page",
        lambda **kw: ([{
            "id": "x1", "dossier_id": "d1",
            "date": datetime(2026, 7, 21, tzinfo=UTC),
            "description": "Timbre", "amount": 5000, "taxable": True,
            "phase": "PRE", "sous_phase": "PRE-00",
        }], None))

    entry = handlers.list_time_entries({"dossier_id": "d1"})["items"][0]
    assert entry["phase"] == "CTS"
    assert entry["sous_phase"] == "CTS-02"
    assert entry["phase_label"] == "Contestation"
    assert entry["created_via"] == "mcp"

    disb = handlers.list_expenses({"dossier_id": "d1"})["items"][0]
    assert disb["phase"] == "PRE"
    assert disb["sous_phase_label"]
    assert disb["created_via"] == ""


def test_the_phase_label_is_bare_never_repeating_the_code(monkeypatch):
    """Row labels read PHASE_LABELS/SOUS_PHASE_LABELS to avoid repeating the code."""
    monkeypatch.setattr(
        handlers.time_entry_model, "list_time_entries_page",
        lambda **kw: ([{"id": "e1", "dossier_id": "d1", "hours": 1.0,
                        "rate": 100, "amount": 100,
                        "phase": "CTS", "sous_phase": "CTS-02"}], None))
    row = handlers.list_time_entries({"dossier_id": "d1"})["items"][0]
    assert "[" not in row["sous_phase_label"]
    assert "CTS-02" not in row["sous_phase_label"]


def test_an_unphased_row_reads_non_renseignee(monkeypatch):
    monkeypatch.setattr(
        handlers.time_entry_model, "list_time_entries_page",
        lambda **kw: ([{"id": "e1", "dossier_id": "d1", "hours": 1.0,
                        "rate": 100, "amount": 100}], None))
    row = handlers.list_time_entries({"dossier_id": "d1"})["items"][0]
    assert row["phase"] == "" and row["sous_phase"] == ""
    assert row["phase_label"] == "Non renseignée"
    assert row["sous_phase_label"] == "Non renseignée"


def test_a_task_row_carries_its_phase_too(monkeypatch):
    monkeypatch.setattr(
        handlers.task_model, "list_tasks",
        lambda **kw: [{"id": "t1", "title": "Déposer", "status": "à_faire",
                       "phase": "INS", "sous_phase": "INS-00"}])
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk",
                        lambda ids: {})
    row = handlers.list_tasks({})["items"][0]
    assert row["phase"] == "INS"
    assert row["phase_label"]


def test_list_time_entries_routes_the_unsupported_combo_in_python(monkeypatch):
    """dossier_id + billable_filter bypasses unindexed Firestore query by filtering billable in Python."""
    captured = {}

    def _page(**kw):
        captured.update(kw)
        return ([
            {"id": "e1", "dossier_id": "d1", "billable": True,
             "invoiced": False, "hours": 1.0, "amount": 25000,
             "date": datetime(2026, 7, 1, tzinfo=UTC)},
            {"id": "e2", "dossier_id": "d1", "billable": True,
             "invoiced": True, "hours": 2.0, "amount": 50000,
             "date": datetime(2026, 7, 2, tzinfo=UTC)},
        ], None)

    monkeypatch.setattr(handlers.time_entry_model,
                        "list_time_entries_page", _page)
    payload = handlers.list_time_entries(
        {"dossier_id": "d1", "billable_filter": "non_facture"}
    )
    assert "billable_filter" not in captured
    assert captured["dossier_id"] == "d1"
    assert [i["id"] for i in payload["items"]] == ["e1"]


def test_list_expenses_truncation_reflects_the_window(monkeypatch):
    """truncated reflects a full model window cursor even when Python filtering returns fewer rows."""
    rows = [{"id": "x1", "dossier_id": "d1", "amount": 5000, "taxable": True,
             "invoiced": False, "category": "expertise",
             "date": datetime(2026, 7, 1, tzinfo=UTC)}]
    monkeypatch.setattr(handlers.expense_model, "list_expenses_page",
                        lambda **kw: (rows, "curseur-opaque"))
    payload = handlers.list_expenses({})
    assert payload["count"] == 1
    assert payload["truncated"] is True


def test_billing_snapshot_unknown_dossier_is_found_false(monkeypatch):
    _stub_dossier_reads(monkeypatch, lambda i: None)
    payload = handlers.get_billing_snapshot({"dossier_id": "missing"})
    assert payload["found"] is False
    assert "total_invoiced_cents" not in payload


def test_billing_snapshot_dossier_caps_rows_at_50(monkeypatch):
    entries = [{"id": f"e{i}", "date": datetime(2026, 6, 1, tzinfo=UTC),
                "description": "Travail", "hours": 1.0, "rate": 25000,
                "amount": 25000} for i in range(60)]
    _stub_dossier_reads(monkeypatch,
                        lambda i: {"id": i, "title": "T"})
    monkeypatch.setattr(handlers.time_entry_model, "get_time_summary",
                        lambda d: {"total_hours": 60.0, "total_billable_amount": 0,
                                   "unbilled_hours": 60.0, "unbilled_amount": 0})
    monkeypatch.setattr(handlers.expense_model, "get_expense_summary",
                        lambda d: {"total_expenses": 0, "unbilled_expenses": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_summary",
                        lambda d: {"count": 0, "total_invoiced": 0,
                                   "total_paid": 0, "total_outstanding": 0})
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_time_entries",
                        lambda d: entries)
    monkeypatch.setattr(handlers.expense_model, "get_unbilled_expenses",
                        lambda d: [])
    payload = handlers.get_billing_snapshot({"dossier_id": "d1"})
    assert len(payload["unbilled_time_entries"]) == 50
    assert payload["unbilled_time_entries_truncated"] is True
    assert payload["unbilled_time_entries"][0]["date"] == "2026-06-01"


# ── protocol steps ──────────────────────────────────────────────────────

def test_list_protocol_steps_derives_overdue_without_writes(monkeypatch):
    # Freeze today_mtl so deadline prorogation never depends on wall-clock time.
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    past = datetime(2026, 7, 24, tzinfo=UTC)
    future = datetime(2026, 8, 28, tzinfo=UTC)
    protocol = {"id": "p1", "title": "Protocole de l'instance",
                "protocol_type": "cq_simplifié", "status": "actif",
                "start_date": datetime(2026, 5, 1, tzinfo=UTC),
                "steps": [
                    {"id": "s1", "order": 1, "title": "Dépôt", "status": "à_venir",
                     "deadline_date": past},
                    {"id": "s2", "order": 2, "title": "Interrogatoires",
                     "status": "complété", "deadline_date": past},
                    {"id": "s3", "order": 3, "title": "Mise en état",
                     "status": "à_venir", "deadline_date": future},
                ]}

    def forbidden(*a, **kw):
        raise AssertionError("check_overdue_steps writes to Firestore — never call it")

    monkeypatch.setattr(handlers.protocol_model, "check_overdue_steps", forbidden)
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_for_dossier",
                        lambda d, active_only=True: protocol)
    _stub_dossier_reads(monkeypatch,
                        lambda d: _dossier(did=d, fn="2026-018"))
    payload = handlers.list_protocol_steps({"dossier_id": "d1"})
    steps = payload["protocols"][0]["steps"]
    assert [s["is_overdue"] for s in steps] == [True, False, False]
    assert payload["has_active_protocol"] is True
    assert payload["protocols"][0]["regime_mismatch"] is True
    assert payload["protocols"][0]["dossier_tribunal"] == "Cour supérieure"


def test_step_and_task_due_today_are_not_overdue(monkeypatch):
    # Freeze today_mtl so 00:00-04:00 UTC runs test 'due today' reliably.
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    today_midnight = datetime(2026, 7, 31, tzinfo=UTC)
    protocol = {"id": "p1", "status": "actif",
                "steps": [{"id": "s1", "order": 1, "title": "Dépôt",
                           "status": "à_venir", "deadline_date": today_midnight}]}
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_for_dossier",
                        lambda d, active_only=True: protocol)
    _stub_dossier_reads(monkeypatch,
                        lambda d: _dossier(did=d))
    payload = handlers.list_protocol_steps({"dossier_id": "d1"})
    assert payload["protocols"][0]["steps"][0]["is_overdue"] is False

    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range",
                        lambda a, b, limit=100: [])
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: [_task(due=today_midnight)])
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 0)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 0.0, "amount": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total", lambda: 0)
    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda billable_filter=None, **kw: {"amount": 0})
    agenda = handlers.get_agenda({})
    assert agenda["urgent_tasks"][0]["is_overdue"] is False


def test_list_documents_folder_filter_survives_query(monkeypatch):
    docs = [
        {"id": "a", "folder_id": "f1", "display_name": "Contrat.pdf",
         "file_type": "application/pdf", "file_size": 10, "version": 1},
        {"id": "b", "folder_id": "f2", "display_name": "Contrat 2.pdf",
         "file_type": "application/pdf", "file_size": 10, "version": 1},
    ]
    monkeypatch.setattr(handlers.document_model, "list_documents",
                        lambda **kw: docs)
    monkeypatch.setattr(handlers.folder_model, "get_folder_breadcrumb",
                        lambda d, f: [{"id": "f1", "name": "Procédures"}])
    payload = handlers.list_documents(
        {"dossier_id": "d1", "folder_id": "f1", "query": "contrat"}
    )
    assert [d["id"] for d in payload["items"]] == ["a"]
    assert payload["folder_path"] == "Procédures"


def test_list_protocol_steps_history(monkeypatch):
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_for_dossier",
                        lambda d, active_only=True: None)
    _stub_dossier_reads(monkeypatch,
                        lambda d: _dossier(did=d))
    monkeypatch.setattr(handlers.protocol_model, "list_protocols_for_dossier",
                        lambda d: [{"id": "p1"}, {"id": "p2"}])
    monkeypatch.setattr(handlers.protocol_model, "get_protocol",
                        lambda pid: {"id": pid, "status": "complété", "steps": []})
    payload = handlers.list_protocol_steps(
        {"dossier_id": "d1", "include_history": True}
    )
    assert len(payload["protocols"]) == 2
    assert payload["has_active_protocol"] is False


# ── judicial deadline ───────────────────────────────────────────────────

def test_compute_judicial_deadline_weekend_extension():
    # 2026-07-03 + 8 days = 2026-07-11, a Saturday → Monday 2026-07-13.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2026-07-03", "delay_days": 8, "direction": "after"}
    )
    assert payload["raw_date"] == "2026-07-11"
    assert payload["deadline"] == "2026-07-13"
    assert payload["was_adjusted"] is True
    assert "samedi" in payload["adjustment_reason"]
    assert "art. 83 al. 3 C.p.c." in payload["adjustment_reason"]


def test_compute_judicial_deadline_holiday_extension():
    # 2027-06-24 (Fête nationale, a Thursday) → Friday 2027-06-25.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2027-06-20", "delay_days": 4, "direction": "after"}
    )
    assert payload["raw_date"] == "2027-06-24"
    assert payload["deadline"] == "2027-06-25"
    assert "jour férié" in payload["adjustment_reason"]


def test_compute_judicial_deadline_extends_past_26_december(monkeypatch):
    """Art. 82 C.p.c.: 26 December is a civil-procedure holiday every year and extends deadlines."""
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2025-12-24", "delay_days": 2, "direction": "after"}
    )
    assert payload["raw_date"] == "2025-12-26"
    assert payload["deadline"] == "2025-12-29"
    assert payload["was_adjusted"] is True
    assert "art. 82 C.p.c." in payload["adjustment_reason"]


def test_compute_judicial_deadline_names_an_art_82_day_skipped_on_the_way():
    """Deadlines starting on Christmas and crossing 26 December cite art. 82 C.p.c. in the reason."""
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2025-12-24", "delay_days": 1, "direction": "after"}
    )
    assert payload["raw_date"] == "2025-12-25"
    assert payload["deadline"] == "2025-12-29"
    reason = payload["adjustment_reason"]
    assert reason.startswith("2025-12-25 est un jour férié québécois")
    assert "2025-12-26 également sauté" in reason
    assert "art. 82 C.p.c." in reason

    # Same on New Year's Day → Fri 2 Jan 2026 skipped too.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2025-12-31", "delay_days": 1, "direction": "after"}
    )
    assert payload["deadline"] == "2026-01-05"
    assert "2026-01-02 également sauté" in payload["adjustment_reason"]

    # Backward: Sat 27 Dec 2025 → Wed 24 Dec, passing Fri 26 and Thu 25.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2026-01-06", "delay_days": 10, "direction": "before"}
    )
    assert payload["raw_date"] == "2025-12-27"
    assert payload["deadline"] == "2025-12-24"
    assert "2025-12-26 également sauté" in payload["adjustment_reason"]
    assert "reculé par prudence" in payload["adjustment_reason"]
    assert "délai à rebours" in payload["adjustment_reason"]


def test_compute_judicial_deadline_says_nothing_of_art_82_when_not_crossed():
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2025-03-01", "delay_days": 15, "direction": "after"}
    )
    assert payload["deadline"] == "2025-03-17"
    assert "art. 82" not in payload["adjustment_reason"]
    # A 26 Dec that is a Saturday (2026) is skipped as a weekend anyway.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2026-12-24", "delay_days": 1, "direction": "after"}
    )
    assert payload["raw_date"] == "2026-12-25"
    assert payload["deadline"] == "2026-12-28"
    assert "également sauté" not in payload["adjustment_reason"]


def test_compute_judicial_deadline_june_25_is_juridical():
    """June 24 on a Sunday has no substitute under art. 61(23) e) L.i., so June 25 is juridical."""
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2029-06-22", "delay_days": 3, "direction": "after"}
    )
    assert payload["deadline"] == "2029-06-25"
    assert payload["was_adjusted"] is False
    assert payload["adjustment_reason"] is None


def test_compute_judicial_deadline_backward_direction():
    # 10 days before 2026-07-13 (Monday) = 2026-07-03 (Friday): juridical.
    payload = handlers.compute_judicial_deadline(
        {"start_date": "2026-07-13", "delay_days": 10, "direction": "before"}
    )
    assert payload["deadline"] == "2026-07-03"
    assert payload["was_adjusted"] is False
    assert payload["adjustment_reason"] is None


# ── court file number ───────────────────────────────────────────────────

def test_parse_court_file_number_success():
    payload = handlers.parse_court_file_number(
        {"court_file_number": "500-05-123456-241"}
    )
    assert payload["greffe_number"] == "500"
    assert payload["tribunal"] == "Cour supérieure"
    assert payload["palais_de_justice"] == "Montréal"
    assert payload["is_administrative"] is False
    assert payload["parse_error"] is None
    assert "format_warning" not in payload


def test_parse_court_file_number_incomplete_warns_without_failing():
    payload = handlers.parse_court_file_number(
        {"court_file_number": "500-17-12"}
    )
    assert payload["greffe_number"] == "500"
    assert payload["juridiction_number"] == "17"
    assert payload["tribunal"] == "Cour supérieure"
    assert payload["parse_error"] is None
    assert "NNN-NN-NNNNNN-NNN" in payload["format_warning"]


def test_parse_court_file_number_unicode_dashes_warn_but_resolve_and_spaces_fail():
    payload = handlers.parse_court_file_number(
        {"court_file_number": "500\u201305\u2013123456\u2013241"}
    )
    assert payload["greffe_number"] == "500"
    assert payload["juridiction_number"] == "05"
    assert payload["tribunal"] == "Cour supérieure"
    assert payload["parse_error"] is None
    assert "Tiret(s) typographique(s)" in payload["format_warning"]

    spaced = handlers.parse_court_file_number(
        {"court_file_number": "500 17 123456 241"}
    )
    assert spaced["parse_error"] is not None


def test_parse_court_file_number_administrative():
    payload = handlers.parse_court_file_number({"court_file_number": "TAL-12345"})
    assert payload["is_administrative"] is True
    assert payload["tribunal"] == "Tribunal administratif du logement"
    assert payload["parse_error"] is None


def test_parse_court_file_number_federal_is_not_administrative():
    """Federal courts resolve by prefix and are not flagged as administrative tribunals."""
    for raw in ("C.F.-T-1234-26", "CF-T-1234-26"):
        payload = handlers.parse_court_file_number({"court_file_number": raw})
        assert payload["tribunal"] == "Cour fédérale", raw
        assert payload["is_administrative"] is False, raw
        assert payload["parse_error"] is None, raw


def test_parse_court_file_number_unmapped_prefix_keeps_historical_shape():
    payload = handlers.parse_court_file_number({"court_file_number": "XYZ-9999"})
    assert payload["is_administrative"] is True
    assert payload["tribunal"] is None
    assert payload["parse_error"] is None


def _wdossier(status="actif"):
    return {
        "id": "d1", "file_number": "2026-001",
        "title": "Tremblay c. Lavoie", "status": status,
    }


@pytest.fixture
def bumps(monkeypatch):
    recorded = {"bump": [], "tombstone": []}
    monkeypatch.setattr(handlers, "bump_ctag", lambda n: recorded["bump"].append(n))
    monkeypatch.setattr(
        handlers, "remove_tombstone",
        lambda n, r: recorded["tombstone"].append((n, r)),
    )
    return recorded


@pytest.fixture
def created(monkeypatch):
    seen = {}

    def _create(data):
        seen.update(data)
        return {
            **data, "id": "n-new",
            "created_at": datetime(2026, 7, 22, 14, 0, tzinfo=UTC),
            "updated_at": datetime(2026, 7, 22, 14, 0, tzinfo=UTC),
        }, []

    monkeypatch.setattr(handlers.note_model, "create_note", _create)
    return seen


# ── The DavX5 hinge ─────────────────────────────────────────────────────

def test_create_note_bumps_the_dossier_ctag(monkeypatch, bumps, created):
    """create_note triggers the dossier CTag bump omitted by models/note."""
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    payload = handlers.create_note(
        {"dossier_id": "d1", "title": "Recherche", "content": "Corps"}
    )
    assert bumps["bump"] == ["dossier:d1"]
    assert bumps["tombstone"] == [("dossier:d1", "n-new")]
    assert payload["created"] is True
    assert payload["dav_synced"] is True
    assert payload["note"]["id"] == "n-new"


def test_append_to_note_bumps_the_dossier_ctag(monkeypatch, bumps):
    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Déjà là"},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Déjà là"},
    )
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    monkeypatch.setattr(
        handlers.note_model, "update_note",
        lambda nid, data, *, expected_etag=None: ({"id": nid, "dossier_id": "d1", **data}, []),
    )
    payload = handlers.append_to_note({"note_id": "n1", "content": "Suite"})
    assert bumps["bump"] == ["dossier:d1"]
    assert bumps["tombstone"] == []
    assert payload["appended"] is True


def test_ctag_bump_failure_still_reports_the_write_as_a_success(
    monkeypatch, created
):
    """Failed CTag bump after commit still reports success so the caller does not duplicate."""
    def _boom(_name):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(handlers, "bump_ctag", _boom)
    monkeypatch.setattr(handlers, "remove_tombstone", lambda n, r: None)
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    payload = handlers.create_note(
        {"dossier_id": "d1", "title": "T", "content": "C"}
    )
    assert payload["created"] is True
    assert payload["note"]["id"] == "n-new"
    assert payload["dav_synced"] is False
    assert any("Ne pas réessayer" in w for w in payload["warnings"])


# ── Dossier resolution ──────────────────────────────────────────────────

def test_create_note_refuses_an_unknown_dossier(monkeypatch, bumps):
    """Unknown dossier_id refuses rather than defaulting to Général."""
    _stub_dossier_reads(monkeypatch, lambda i: None)

    def _must_not_run(_data):
        raise AssertionError("create_note reached the model with a bad dossier")

    monkeypatch.setattr(handlers.note_model, "create_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="Dossier introuvable"):
        handlers.create_note({"dossier_id": "nope", "title": "T", "content": "C"})
    assert bumps["bump"] == []


def test_create_note_denormalizes_dossier_labels(monkeypatch, bumps, created):
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    handlers.create_note({"dossier_id": "d1", "title": "T", "content": "C"})
    assert created["dossier_file_number"] == "2026-001"
    assert created["dossier_title"] == "Tremblay c. Lavoie"


def test_closed_dossier_write_is_flagged_not_silently_invisible(
    monkeypatch, bumps, created
):
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier("fermé")
    )
    payload = handlers.create_note(
        {"dossier_id": "d1", "title": "T", "content": "C"}
    )
    assert payload["created"] is True
    assert payload["dav_synced"] is False
    assert any("fermé" in w for w in payload["warnings"])


# ── Whitelist: no overwrite-by-id ───────────────────────────────────────

def test_create_note_never_forwards_caller_supplied_identity(
    monkeypatch, bumps, created
):
    """create_note strips caller-supplied identity fields so set() cannot overwrite existing notes."""
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    handlers.create_note({
        "dossier_id": "d1", "title": "T", "content": "C",
        "id": "victim", "vjournal_uid": "x", "created_at": "2020-01-01",
        "etag": "e", "pinned": True,
    })
    assert "id" not in created
    assert "vjournal_uid" not in created
    assert "created_at" not in created
    assert "etag" not in created
    assert created["pinned"] is False
    assert set(created) == {
        "dossier_id", "dossier_file_number", "dossier_title",
        "title", "content", "category", "pinned",
    }


def test_append_only_ever_updates_content(monkeypatch, bumps):
    seen = {}
    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "A",
                   "etag": "e-lu"},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "A",
                   "etag": "e-lu"},
    )
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    handed = {}

    def _update(nid, data, *, expected_etag=None):
        seen.update(data)
        handed["expected_etag"] = expected_etag
        return {"id": nid, "dossier_id": "d1", **data}, []

    monkeypatch.setattr(handlers.note_model, "update_note", _update)
    handlers.append_to_note(
        {"note_id": "n1", "content": "B", "dossier_id": "autre"}
    )
    assert set(seen) == {"content"}
    assert seen["content"].startswith("A")
    assert handed == {"expected_etag": "e-lu"}


# ── Creators ────────────────────────────────────────────────────────────


def test_create_task_bumps_collection_for_and_pins_status(monkeypatch, bumps):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    created = {}

    def _create(data):
        created.update(data)
        return {**data, "id": "t-new"}, []

    monkeypatch.setattr(handlers.task_model, "create_task", _create)
    payload = handlers.create_task({
        "dossier_id": "d1", "title": "Produire la réponse",
        "due_date": "2026-08-05",
        "status": "terminée", "id": "victim", "completed_date": "2020-01-01",
    })
    assert bumps["bump"] == ["dossier:d1"]
    assert payload["ctag_bumped"] is True
    assert created["status"] == "à_faire"
    assert "id" not in created
    assert "completed_date" not in created
    assert created["dossier_file_number"] == "2026-001"
    assert created["created_via"] == "mcp"
    assert "Créée par Claude" in created["description"]


def test_create_task_general_stores_none_and_bumps_tasks(monkeypatch, bumps):
    """Tasks use None for Général (notes/hearings use ''), matching dav.sync.collection_for."""
    created = {}

    def _create(data):
        created.update(data)
        return {**data, "id": "t-new"}, []

    monkeypatch.setattr(handlers.task_model, "create_task", _create)
    handlers.create_task({"title": "Veille hebdo"})
    assert created["dossier_id"] is None
    assert bumps["bump"] == ["general"]


def test_create_task_refuses_unknown_dossier_without_writing(monkeypatch, bumps):
    _stub_dossier_reads(monkeypatch, lambda i: None)

    def _must_not_run(_data):
        raise AssertionError("create_task reached the model with a bad dossier")

    monkeypatch.setattr(handlers.task_model, "create_task", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="Dossier introuvable"):
        handlers.create_task({"dossier_id": "nope", "title": "T"})
    assert bumps["bump"] == []


def test_create_task_refuses_the_2000_char_ceiling(monkeypatch, bumps):
    """Exceeding task 2000-char limit fails loudly rather than truncating silently."""
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    with pytest.raises(tools.ToolArgumentError, match="2000"):
        handlers.create_task({"dossier_id": "d1", "title": "T",
                              "description": "x" * 2001})


def test_create_hearing_times_are_montreal_and_bump_fires(monkeypatch, bumps):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    created = {}

    def _create(data):
        created.update(data)
        return {**data, "id": "h-new"}, []

    monkeypatch.setattr(handlers.hearing_model, "create_hearing", _create)
    handlers.create_hearing({
        "dossier_id": "d1", "title": "Interrogatoire",
        "hearing_type": "interrogatoire",
        "date": "2026-09-10", "start_time": "09:30",
        "id": "victim", "vevent_uid": "x",
    })
    assert bumps["bump"] == ["dossier:d1"]
    assert created["start_datetime"].hour == 13
    assert created["start_datetime"].tzinfo is not None
    assert "id" not in created
    assert "vevent_uid" not in created
    assert created["created_via"] == "mcp"
    assert "Créée par Claude" in created["notes"]


def test_create_hearing_defaults_to_rencontre(monkeypatch, bumps):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    created = {}
    monkeypatch.setattr(
        handlers.hearing_model, "create_hearing",
        lambda data: (created.update(data) or ({**data, "id": "h"}, [])),
    )
    payload = handlers.create_hearing(
        {"dossier_id": "d1", "title": "Rendez-vous", "date": "2026-09-10"}
    )
    assert created["hearing_type"] == "rencontre"
    assert payload["entity"]["forum"] == "extrajudiciaire"
    assert created["all_day"] is True


def test_create_time_entry_defaults_to_the_dossier_rate(monkeypatch):
    from tests._fake_firestore import install
    import mcp.write_support as write_support
    install(monkeypatch, write_support)
    _stub_dossier_reads(monkeypatch,
        lambda i: {**_wdossier(), "hourly_rate": 32500},
    )
    created = []
    monkeypatch.setattr(
        handlers.time_entry_model, "create_time_entries_bulk",
        lambda rows: (created.extend(rows) or [{**rows[0], "id": "e",
                                               "amount": 48750}], []),
    )
    payload = handlers.create_time_entries_bulk({
        "entries": [{"dossier_id": "d1", "date": "2026-07-30",
                     "description": "Rédaction", "hours": 1.5}],
        "idempotency_key": "cle-tools-t-1",
    })
    assert created[0]["rate"] == 32500
    assert created[0]["invoiced"] is False
    assert created[0]["created_via"] == "mcp"
    assert "Claude" not in created[0]["description"]
    assert "ctag_bumped" not in payload


def test_create_expense_requires_dossier_and_positive_amount(monkeypatch):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    errors = tools.validate_args(
        tools.TOOLS["create_expenses_bulk"]["input_schema"],
        {"entries": [{"date": "2026-07-30", "description": "X", "amount_cents": 100}],
         "idempotency_key": "cle-tools-e-1"})
    assert any("dossier_id" in e for e in errors)
    errors2 = tools.validate_args(
        tools.TOOLS["create_expenses_bulk"]["input_schema"],
        {"entries": [{"dossier_id": "d1", "date": "2026-07-30",
                      "description": "X", "amount_cents": 0}],
         "idempotency_key": "cle-tools-e-2"})
    assert any("amount_cents" in e for e in errors2)


def test_wp16_enums_track_the_models():
    """Schema enums track model vocabularies (tools.py avoids importing models)."""
    from models import expense as expense_model
    from models import hearing as hearing_model
    from models import task as task_model

    assert (tools.TOOLS["create_task"]["input_schema"]["properties"]
            ["priority"]["enum"] == list(task_model.VALID_PRIORITIES))
    assert (tools.TOOLS["create_task"]["input_schema"]["properties"]
            ["category"]["enum"] == list(task_model.VALID_CATEGORIES))
    assert (tools.TOOLS["create_hearing"]["input_schema"]["properties"]
            ["hearing_type"]["enum"] == list(hearing_model.VALID_HEARING_TYPES))
    assert (tools.TOOLS["create_expenses_bulk"]["input_schema"]["properties"]
            ["entries"]["items"]["properties"]["category"]["enum"]
            == list(expense_model.VALID_CATEGORIES))


# ── Dossier mutators ────────────────────────────────────────────────────


def _wdossier_parties(**over):
    doc = {
        **_wdossier(),
        "clients": [{"id": "p1", "name": "Jean Tremblay"}],
        "opposing_parties": [{"id": "p2", "name": "Paul Lavoie"}],
    }
    doc.update(over)
    return doc


def test_complete_dossier_fills_only_the_empty_fields(monkeypatch):
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(domaine="", action="", sommaire=""),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data)
                           or ({**_wdossier_parties(), **data}, [])),
    )
    payload = handlers.complete_dossier({
        "dossier_id": "d1", "domaine": "REC", "action": "REC-01",
        "sommaire": "Réclamation sur compte.",
    })
    assert set(written) == {"domaine", "action", "sommaire"}
    assert payload["fields_set"] == ["action", "domaine", "sommaire"]
    assert "prescription_status" in payload


def test_complete_dossier_conflict_is_atomic(monkeypatch):
    """One conflicting field rejects the entire complete_dossier call atomically."""
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(domaine="REC", sommaire=""),
    )

    def _must_not_run(_did, _data):
        raise AssertionError("conflict must refuse BEFORE update_dossier")

    monkeypatch.setattr(handlers.dossier_model, "update_dossier", _must_not_run)
    with pytest.raises(tools.ToolArgumentError,
                       match="complete_dossier n'écrase jamais") as refused:
        handlers.complete_dossier({
            "dossier_id": "d1", "domaine": "CON",
            "sommaire": "Nouveau résumé.",
        })
    assert "update_dossier" in str(refused.value)
    assert "dans l'application" not in str(refused.value)


def test_complete_dossier_default_value_counts_as_empty(monkeypatch):
    """Fields still equal to model defaults count as empty and fillable."""
    defaults = handlers.dossier_model.field_defaults()
    assert defaults["hourly_rate"] == 30000
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(hourly_rate=30000),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data)
                           or ({**_wdossier_parties(), **data}, [])),
    )
    handlers.complete_dossier({"dossier_id": "d1", "hourly_rate": 35000})
    assert written == {"hourly_rate": 35000}


def test_complete_dossier_identical_values_are_a_quiet_skip(monkeypatch):
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(domaine="REC", sommaire=""),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data)
                           or ({**_wdossier_parties(), **data}, [])),
    )
    payload = handlers.complete_dossier({
        "dossier_id": "d1", "domaine": "REC",
        "sommaire": "Résumé.",
    })
    assert written == {"sommaire": "Résumé."}
    assert payload["fields_already_identical"] == ["domaine"]
    with pytest.raises(tools.ToolArgumentError, match="déjà ces valeurs"):
        handlers.complete_dossier({"dossier_id": "d1", "domaine": "REC"})


def test_complete_dossier_court_file_number_derives_fill_only(monkeypatch):
    """court_file_number derives tribunal fields fill-only without overwriting set values."""
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(
            court_file_number="", tribunal="Cour d'appel",
        ),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data)
                           or ({**_wdossier_parties(), **data}, [])),
    )
    handlers.complete_dossier({
        "dossier_id": "d1", "court_file_number": "500-05-123456-241",
    })
    assert written["court_file_number"] == "500-05-123456-241"
    assert written["district_judiciaire"] == "Montréal"
    assert written["greffe_number"] == "500"
    assert "tribunal" not in written


def test_record_signification_refuses_a_stranger_partie(monkeypatch):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier_parties())

    def _must_not_run(_did, _data):
        raise AssertionError("stranger partie reached update_dossier")

    monkeypatch.setattr(handlers.dossier_model, "update_dossier", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="partie au dossier"):
        handlers.record_signification({
            "dossier_id": "d1", "partie_id": "p9",
            "date": "2026-07-15", "mode": "huissier",
        })


def test_record_signification_supersedes_marks_the_old_entry(monkeypatch):
    old = {
        "id": "sig-old", "partie_id": "p2",
        "date": datetime(2026, 7, 1, tzinfo=timezone.utc),
        "mode": "huissier", "huissier_id": "", "pv_document_id": "",
        "superseded_by": "", "confirmee": True,
    }
    _stub_dossier_reads(monkeypatch,
        lambda i: _wdossier_parties(significations=[dict(old)]),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data)
                           or ({**_wdossier_parties(), **data}, [])),
    )
    payload = handlers.record_signification({
        "dossier_id": "d1", "partie_id": "p2", "date": "2026-07-15",
        "mode": "huissier", "supersedes": "sig-old", "confirmee": True,
    })
    stored = {s["id"]: s for s in written["significations"]}
    new_id = payload["entity"]["id"]
    assert stored["sig-old"]["superseded_by"] == new_id
    assert stored[new_id]["superseded_by"] == ""
    with pytest.raises(tools.ToolArgumentError, match="introuvable"):
        handlers.record_signification({
            "dossier_id": "d1", "partie_id": "p2", "date": "2026-07-20",
            "mode": "huissier", "supersedes": "nope",
        })


def test_record_prescription_event_validates_through_the_model(monkeypatch):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier_parties())

    def _must_not_run(_did, _data):
        raise AssertionError("invalid event reached update_dossier")

    monkeypatch.setattr(handlers.dossier_model, "update_dossier", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="invalide"):
        handlers.record_prescription_event({
            "dossier_id": "d1", "type": "bogus", "date": "2026-05-15",
        })
    with pytest.raises(tools.ToolArgumentError, match="date de fin"):
        handlers.record_prescription_event({
            "dossier_id": "d1", "type": "suspension", "date": "2026-05-15",
        })


def test_record_prescription_event_answers_the_question_it_was_called_for(
    monkeypatch,
):
    """record_prescription_event derives post-event status from the updated dossier."""
    base = _wdossier_parties(prescription_events=[], prise_action_date=None)
    _stub_dossier_reads(monkeypatch, lambda i: dict(base),
    )
    written = {}
    monkeypatch.setattr(
        handlers.dossier_model, "update_dossier",
        lambda did, data, *, expected_etag=None: (written.update(data) or ({**base, **data}, [])),
    )
    payload = handlers.record_prescription_event({
        "dossier_id": "d1", "type": "interruption_depot",
        "date": "2026-05-15",
    })
    assert [e["type"] for e in written["prescription_events"]] == [
        "interruption_depot"
    ]
    assert payload["prescription_status"] == "interrompue"
    # art. 2896: interruption lasts until judgment — never invent an end date.
    assert payload["prescription_date_effective"] is None


def test_wp17_tools_refuse_an_unknown_dossier(monkeypatch):
    _stub_dossier_reads(monkeypatch, lambda i: None)
    for call in (
        lambda: handlers.complete_dossier({"dossier_id": "x", "domaine": "REC"}),
        lambda: handlers.record_signification(
            {"dossier_id": "x", "partie_id": "p1", "date": "2026-07-15"}),
        lambda: handlers.record_prescription_event(
            {"dossier_id": "x", "type": "renonciation", "date": "2026-07-15"}),
    ):
        with pytest.raises(tools.ToolArgumentError, match="Dossier introuvable"):
            call()


# ── Markdown survival ───────────────────────────────────────────────────

def test_autolinks_are_converted_not_destroyed(monkeypatch, bumps, created):
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    handlers.create_note({
        "dossier_id": "d1", "title": "T",
        "content": "Source: <https://canlii.ca/t/abc123> et <me@example.com>.",
    })
    assert "[https://canlii.ca/t/abc123](https://canlii.ca/t/abc123)" in created["content"]
    assert "[me@example.com](mailto:me@example.com)" in created["content"]


def test_content_the_sanitizer_would_eat_is_refused_loudly(monkeypatch, bumps):
    """Inputs altered by security.sanitize are refused rather than silently losing text."""
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())

    def _must_not_run(_data):
        raise AssertionError("reached the model with content that would be cut")

    monkeypatch.setattr(handlers.note_model, "create_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="chevrons"):
        handlers.create_note({
            "dossier_id": "d1", "title": "T",
            "content": "Si la valeur < 15 000 $ et > 300 000 $, voir art. 2925.",
        })


def test_normalized_content_survives_the_real_sanitizer(monkeypatch, bumps, created):
    from security import sanitize

    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    handlers.create_note({
        "dossier_id": "d1", "title": "T",
        "content": "Voir <https://canlii.ca/t/abc> — art. 2925 C.c.Q.",
    })
    stored = created["content"]
    assert sanitize(stored, max_length=100_000) == stored


# ── The truncation trap ─────────────────────────────────────────────────

def test_append_refuses_rather_than_truncating(monkeypatch, bumps):
    """append_to_note refuses before hitting security.sanitize's silent truncation."""
    from models import note as note_model

    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {
            "id": "n1", "dossier_id": "d1",
            "content": "x" * (note_model.CONTENT_MAX_LENGTH - 10),
        },
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {
            "id": "n1", "dossier_id": "d1",
            "content": "x" * (note_model.CONTENT_MAX_LENGTH - 10),
        },
    )
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())

    def _must_not_run(_nid, _data):
        raise AssertionError("update_note called with content that would truncate")

    monkeypatch.setattr(handlers.note_model, "update_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="trop longue"):
        handlers.append_to_note({"note_id": "n1", "content": "beaucoup de texte"})
    assert bumps["bump"] == []


def test_append_refuses_when_the_JOIN_would_eat_existing_content(
    monkeypatch, bumps
):
    """TAG_RE spans newlines, so appending '>' to a note holding '<' would strip text; check whole joined content."""
    from security import sanitize

    existing = "Le montant en litige est < 15 000 $, donc classe I."
    addition = "La Cour rappelle :\n\n> Le délai court dès la connaissance."
    assert sanitize(existing, max_length=100_000) == existing
    assert sanitize(addition, max_length=100_000) == addition

    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": existing},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": existing},
    )
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())

    def _must_not_run(_nid, _data):
        raise AssertionError("update_note called with content that would be cut")

    monkeypatch.setattr(handlers.note_model, "update_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="Ajout refusé"):
        handlers.append_to_note({"note_id": "n1", "content": addition})
    assert bumps["bump"] == []


def test_refusal_messages_never_quote_the_note_content(monkeypatch, bumps):
    """Refusal messages never quote note content so span exceptions cannot leak privileged text to Cloud Trace."""
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    monkeypatch.setattr(
        handlers.note_model, "create_note",
        lambda d: (_ for _ in ()).throw(AssertionError("must not write")),
    )
    secret = "Stratégie: invoquer <RLRQ c. B-1, r. 5> contre Tremblay"
    with pytest.raises(tools.ToolArgumentError) as exc:
        handlers.create_note(
            {"dossier_id": "d1", "title": "T", "content": secret}
        )
    message = str(exc.value)
    for leaked in ("RLRQ", "Tremblay", "Stratégie", "B-1"):
        assert leaked not in message
    assert "chevrons" in message


def test_append_does_not_claim_a_closed_dossier_when_the_lookup_merely_failed(
    monkeypatch, bumps
):
    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "A"},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "A"},
    )
    _stub_dossier_reads(monkeypatch, lambda i: None)
    monkeypatch.setattr(
        handlers.note_model, "update_note",
        lambda nid, data, *, expected_etag=None: ({"id": nid, "dossier_id": "d1", **data}, []),
    )
    payload = handlers.append_to_note({"note_id": "n1", "content": "B"})
    assert payload["ctag_bumped"] is True
    assert payload["dav_synced"] is True
    assert payload["warnings"] == []


def test_closed_dossier_still_reports_the_ctag_bump_as_having_happened(
    monkeypatch, bumps, created
):
    """Closed dossiers bump CTag cleanly while reporting dav_synced=False."""
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier("archivé")
    )
    payload = handlers.create_note(
        {"dossier_id": "d1", "title": "T", "content": "C"}
    )
    assert bumps["bump"] == ["dossier:d1"]
    assert payload["ctag_bumped"] is True
    assert payload["dav_synced"] is False


def test_append_refuses_an_unknown_note(monkeypatch, bumps):
    monkeypatch.setattr(handlers.note_model, "get_note", lambda i: None)
    monkeypatch.setattr(handlers.note_model, "get_note_strict", lambda i: None)
    with pytest.raises(tools.ToolArgumentError, match="Note introuvable"):
        handlers.append_to_note({"note_id": "nope", "content": "C"})
    assert bumps["bump"] == []


def test_append_refuses_the_analyse_note(monkeypatch, bumps):
    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Analyse",
                   "is_analyse": True},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Analyse",
                   "is_analyse": True},
    )

    def _must_not_run(nid, data):
        raise AssertionError("wrote to the analyse note")

    monkeypatch.setattr(handlers.note_model, "update_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="théorie de la cause"):
        handlers.append_to_note({"note_id": "n1", "content": "Ajout"})
    assert bumps["bump"] == []


def test_mcp_list_notes_includes_the_analyse_note(monkeypatch):
    """MCP list_notes overrides the model default so the analyse note stays visible."""
    seen = {}

    def _list(dossier_id=None, include_analyse=False, **kw):
        seen["include_analyse"] = include_analyse
        return [{"id": "n-a", "dossier_id": dossier_id or "",
                 "title": "Théorie de la cause", "content": "Corps",
                 "category": "stratégie", "pinned": False,
                 "is_analyse": True, "created_at": None, "updated_at": None}]

    monkeypatch.setattr(handlers.note_model, "list_notes", _list)
    payload = handlers.list_notes({"dossier_id": "d1"})
    assert seen["include_analyse"] is True
    assert payload["items"][0]["is_analyse"] is True

    handlers.list_notes({})
    assert seen["include_analyse"] is True


# ── Provenance ──────────────────────────────────────────────────────────

def test_writes_carry_a_dated_provenance_stamp(monkeypatch, bumps, created):
    _stub_dossier_reads(monkeypatch, lambda i: _wdossier())
    monkeypatch.setattr(handlers, "_today_mtl", lambda: date(2026, 7, 22))
    handlers.create_note({"dossier_id": "d1", "title": "T", "content": "Corps"})
    assert created["content"].startswith(
        "*Note rédigée par Claude le 22 juillet 2026*"
    )
    assert created["content"].endswith("Corps")
    assert created["category"] == "recherche"

    seen = {}
    monkeypatch.setattr(
        handlers.note_model, "get_note",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Original"},
    )
    monkeypatch.setattr(
        handlers.note_model, "get_note_strict",
        lambda i: {"id": "n1", "dossier_id": "d1", "content": "Original"},
    )

    def _update(nid, data, *, expected_etag=None):
        seen.update(data)
        return {"id": nid, "dossier_id": "d1", **data}, []

    monkeypatch.setattr(handlers.note_model, "update_note", _update)
    handlers.append_to_note({"note_id": "n1", "content": "Ajout"})
    assert seen["content"].startswith("Original")
    assert "*Ajouté par Claude le 22 juillet 2026*" in seen["content"]
    assert "\n---\n" in seen["content"]


def test_general_note_bumps_the_general_ctag(monkeypatch, bumps, created):
    def _must_not_run(_i):
        raise AssertionError("no dossier lookup when dossier_id is absent")

    _stub_dossier_reads(monkeypatch, _must_not_run)
    payload = handlers.create_note({"title": "Veille", "content": "Corps"})
    assert bumps["bump"] == ["general"]
    assert bumps["tombstone"] == [("general", "n-new")]
    assert created["dossier_id"] == ""
    assert created["dossier_file_number"] == ""
    assert payload["dav_synced"] is True
    assert payload["warnings"] == []


def test_unknown_dossier_is_still_refused_never_downgraded(monkeypatch, bumps):
    """Unknown dossier_id refuses rather than silently filing under Général."""
    _stub_dossier_reads(monkeypatch, lambda i: None)

    def _must_not_run(_data):
        raise AssertionError("wrote a note despite an unknown dossier_id")

    monkeypatch.setattr(handlers.note_model, "create_note", _must_not_run)
    with pytest.raises(tools.ToolArgumentError, match="Dossier introuvable"):
        handlers.create_note(
            {"dossier_id": "inexistant", "title": "T", "content": "C"}
        )
    assert bumps["bump"] == []


def test_list_notes_without_dossier_returns_the_general_ones(monkeypatch):
    monkeypatch.setattr(
        handlers.note_model, "list_notes",
        lambda **kw: [
            {"id": "n1", "dossier_id": "", "title": "Veille", "content": "a"},
            {"id": "n2", "dossier_id": "d1", "title": "Dossier", "content": "b"},
        ],
    )
    payload = handlers.list_notes({})
    assert [i["id"] for i in payload["items"]] == ["n1"]


def test_create_note_schema_no_longer_requires_a_dossier():
    schema = tools.TOOLS["create_note"]["input_schema"]
    assert "dossier_id" not in schema["required"]
    assert "dossier_id" in schema["properties"]
    assert tools.validate_args(schema, {"title": "T", "content": "C"}) == []
    assert "dossier_id" not in tools.TOOLS["list_notes"]["input_schema"].get(
        "required", []
    )


# ── Derived step/task status & deadlines ───────────────────────────────


def _step(status="à_venir", deadline=None, **over):
    doc = {
        "id": "s1", "order": 1, "title": "Réponse",
        "description": "", "cpc_reference": "art. 145(2) C.p.c.",
        "deadline_date": deadline, "status": status,
        "mandatory": True, "deadline_locked": False, "date_confirmed": True,
        "completed_date": None, "linked_task_id": None,
        "linked_hearing_id": None, "notes": "",
    }
    doc.update(over)
    return doc


def test_step_status_is_derived_not_the_stored_fossil():
    """Step status derives from deadline on read rather than trusting stale stored 'en_retard'."""
    row = handlers._step_row(
        _step("en_retard", datetime(2026, 7, 30, tzinfo=UTC)),
        date(2026, 7, 30),
    )
    assert row["status"] == "à_venir"
    assert row["status_stored"] == "en_retard"
    assert row["status_differs"] is True
    assert row["is_overdue"] is False


def test_step_status_and_is_overdue_can_never_contradict():
    """Step status and is_overdue share a single predicate and cannot contradict."""
    today = date(2026, 7, 31)
    offsets = [-10, -1, 0, 1, 10, None]
    for stored in ("à_venir", "en_cours", "en_retard", "complété", ""):
        for offset in offsets:
            deadline = (
                None if offset is None
                else datetime(2026, 7, 31, tzinfo=UTC) + timedelta(days=offset)
            )
            row = handlers._step_row(_step(stored, deadline), today)
            assert (row["status"] == "en_retard") == row["is_overdue"], (
                stored, offset, row["status"], row["is_overdue"]
            )
            if stored == "complété":
                assert row["status"] == "complété"
                assert row["is_overdue"] is False


def test_completion_is_a_fact_never_re_derived():
    row = handlers._step_row(
        _step("complété", datetime(2020, 1, 1, tzinfo=UTC)), date(2026, 7, 31)
    )
    assert row["status"] == "complété"
    assert row["status_differs"] is False


def test_undated_step_keeps_en_cours_but_falls_back_to_a_venir():
    today = date(2026, 7, 31)
    assert handlers._step_row(_step("en_cours", None), today)["status"] == "en_cours"
    assert handlers._step_row(_step("en_retard", None), today)["status"] == "à_venir"


def test_task_row_carries_is_overdue_on_every_surface():
    today = date(2026, 7, 31)
    late = handlers._task_row(
        {"id": "t", "status": "à_faire",
         "due_date": datetime(2026, 7, 30, tzinfo=UTC)}, today=today)
    assert late["is_overdue"] is True
    due_today = handlers._task_row(
        {"id": "t", "status": "à_faire",
         "due_date": datetime(2026, 7, 31, tzinfo=UTC)}, today=today)
    assert due_today["is_overdue"] is False
    undated = handlers._task_row({"id": "t", "status": "à_faire"}, today=today)
    assert undated["is_overdue"] is False


def test_a_closed_task_is_never_overdue():
    today = date(2026, 7, 31)
    for status in ("terminée", "annulée"):
        row = handlers._task_row(
            {"id": "t", "status": status,
             "due_date": datetime(2020, 1, 1, tzinfo=UTC)}, today=today)
        assert row["is_overdue"] is False, status


def _agenda_world(monkeypatch, *, hearings=(), tasks=(), steps=()):
    captured = {}

    def _range(start, end, limit=100):
        captured["hearing_start"] = start
        captured["hearing_end"] = end
        return list(hearings)

    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range", _range)
    monkeypatch.setattr(handlers.task_model, "list_urgent_tasks",
                        lambda cutoff, limit=50: list(tasks))
    monkeypatch.setattr(handlers.protocol_model, "list_urgent_steps",
                        lambda cutoff, limit=50: list(steps))
    monkeypatch.setattr(handlers.dossier_model, "list_prescription_alerts",
                        lambda cutoff, limit=50: [])
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    monkeypatch.setattr(handlers.dossier_model, "count_open", lambda: 3)
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 1.0, "amount": 1000})
    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda **kw: {"amount": 0})
    monkeypatch.setattr(handlers.invoice_model, "get_outstanding_total", lambda: 0)
    return captured


def _freeze_mtl_today(monkeypatch, value: date):
    monkeypatch.setattr(handlers.deadlines, "today_mtl", lambda: value)


def test_get_agenda_window_opens_at_the_civil_day_floor(monkeypatch):
    """get_agenda window opens at UTC midnight of the Montreal day so all-day hearings appear."""
    captured = _agenda_world(monkeypatch)
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    payload = handlers.get_agenda({})
    assert payload["window"]["from"] == "2026-07-31"
    start = captured["hearing_start"]
    assert start == datetime(2026, 7, 31, tzinfo=UTC)
    assert start < datetime(2026, 7, 31, tzinfo=MTL)


def test_get_agenda_is_stable_across_the_utc_day_boundary(monkeypatch):
    """get_agenda window and is_overdue both evaluate on the Montreal civil day across UTC boundaries."""
    step = {"id": "s", "status": "à_venir",
            "deadline_date": datetime(2026, 7, 30, tzinfo=UTC),
            "_dossier_id": "", "_protocol_id": "p", "_protocol_title": "P",
            "_dossier_file_number": ""}
    seen = []
    for _ in range(2):
        _agenda_world(monkeypatch, steps=[step])
        _freeze_mtl_today(monkeypatch, date(2026, 7, 30))
        payload = handlers.get_agenda({})
        seen.append((payload["window"]["from"],
                     payload["urgent_protocol_steps"][0]["is_overdue"],
                     payload["urgent_protocol_steps"][0]["status"]))
    assert seen[0] == seen[1]
    window_from, overdue, status = seen[0]
    assert window_from == "2026-07-30"
    assert overdue is False and status == "à_venir"


def test_get_agenda_urgent_tasks_use_the_montreal_day(monkeypatch):
    task = {"id": "t", "status": "à_faire", "title": "Produire",
            "due_date": datetime(2026, 7, 31, tzinfo=UTC)}
    _agenda_world(monkeypatch, tasks=[task])
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    payload = handlers.get_agenda({})
    assert payload["urgent_tasks"][0]["is_overdue"] is False
    _agenda_world(monkeypatch, tasks=[task])
    _freeze_mtl_today(monkeypatch, date(2026, 8, 1))
    assert handlers.get_agenda({})["urgent_tasks"][0]["is_overdue"] is True


def test_list_protocol_steps_never_writes_and_derives(monkeypatch):
    """Read path derives step status without mutating stored records."""
    def forbidden(*_a, **_k):
        raise AssertionError("check_overdue_steps writes to Firestore")

    monkeypatch.setattr(handlers.protocol_model, "check_overdue_steps", forbidden)
    monkeypatch.setattr(
        handlers.protocol_model, "get_protocol_for_dossier",
        lambda did, active_only=True: {
            "id": "p1", "dossier_id": "d1", "title": "Protocole",
            "protocol_type": "cs_ordinaire", "status": "actif",
            "start_date": None, "end_date": None, "court": "Cour supérieure",
            "notes": "",
            "steps": [_step("en_retard", datetime(2026, 8, 5, tzinfo=UTC))],
        },
    )
    _stub_dossier_reads(monkeypatch,
                        lambda i: {"id": "d1", "tribunal": "Cour supérieure"})
    _freeze_mtl_today(monkeypatch, date(2026, 7, 31))
    payload = handlers.list_protocol_steps({"dossier_id": "d1"})
    step = payload["protocols"][0]["steps"][0]
    assert step["status"] == "à_venir"
    assert step["status_stored"] == "en_retard"
    assert step["is_overdue"] is False


# ── Cursor pagination ──────────────────────────────────────────────────


def _entries(n, *, day_start=1):
    return [
        {"id": f"e{i:03d}",
         "date": datetime(2026, 7, day_start + i, tzinfo=UTC),
         "description": f"Rédaction {i}", "hours": 1.0, "rate": 30000,
         "amount": 30000, "billable": True, "invoiced": False,
         "dossier_id": "d1", "dossier_file_number": "2026-001",
         "dossier_title": "T"}
        for i in range(n)
    ][::-1]


def _paged_model(rows):
    ordered = sorted(rows, key=lambda r: (r["date"], r["id"]), reverse=True)

    def _page(dossier_id=None, billable_filter=None, date_from=None,
              date_to=None, limit=200, cursor=None):
        remaining = ordered
        values = decode_cursor(cursor)
        if values and len(values) == 2:
            marker = (values[0], values[1])
            remaining = [r for r in ordered if (r["date"], r["id"]) < marker]
        window = remaining[:limit]
        nxt = encode_cursor(
            [window[-1]["date"], window[-1]["id"]]
        ) if len(remaining) > limit else None
        return window, nxt

    return _page


def _walk_tool(fn, base_args, key="items"):
    served, cursor, guard = [], None, 0
    while True:
        guard += 1
        assert guard < 60, "tool pagination did not terminate"
        args = dict(base_args)
        if cursor:
            args["cursor"] = cursor
        payload = fn(args)
        served.extend(r["id"] for r in payload[key])
        cursor = payload.get("next_cursor")
        if not cursor:
            assert payload["truncated"] is False or not payload[key], (
                "a last page must not claim there is more without a cursor"
            )
            return served


def test_list_time_entries_walks_a_full_month_without_loss(monkeypatch):
    rows = _entries(31)
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    served = _walk_tool(handlers.list_time_entries, {"limit": 7})
    assert len(served) == 31
    assert len(set(served)) == 31
    assert set(served) == {r["id"] for r in rows}


def test_list_time_entries_pages_newest_first(monkeypatch):
    rows = _entries(5)
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    first = handlers.list_time_entries({"limit": 2})
    assert [r["date"] for r in first["items"]] == ["2026-07-05", "2026-07-04"]
    assert first["truncated"] is True
    assert first["next_cursor"]
    second = handlers.list_time_entries(
        {"limit": 2, "cursor": first["next_cursor"]})
    assert [r["date"] for r in second["items"]] == ["2026-07-03", "2026-07-02"]


def test_next_cursor_is_always_present_never_omitted(monkeypatch):
    rows = _entries(2)
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    payload = handlers.list_time_entries({"limit": 25})
    assert "next_cursor" in payload
    assert payload["next_cursor"] is None
    assert payload["truncated"] is False


def test_cursor_is_minted_from_the_last_ROW_not_the_model_window(monkeypatch):
    """Handler mints next_cursor from the last returned row rather than the unfiltered model window cursor."""
    rows = _entries(6)
    for r in rows[:3]:
        r["billable"] = False
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    served = _walk_tool(
        handlers.list_time_entries,
        {"limit": 2, "dossier_id": "d1", "billable_filter": "billable"},
    )
    billable_ids = {r["id"] for r in rows if r["billable"]}
    assert set(served) == billable_ids
    assert len(served) == len(billable_ids)


def test_a_malformed_cursor_restarts_at_page_one(monkeypatch):
    rows = _entries(3)
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    clean = handlers.list_time_entries({"limit": 25})
    junk = handlers.list_time_entries({"limit": 25, "cursor": "!!not-base64!!"})
    assert [r["id"] for r in junk["items"]] == [r["id"] for r in clean["items"]]


def test_list_expenses_paginates_too(monkeypatch):
    rows = [
        {"id": f"x{i}", "date": datetime(2026, 7, i + 1, tzinfo=UTC),
         "description": "Huissier", "category": "signification",
         "taxable": True, "invoiced": False, "amount": 5000,
         "dossier_id": "d1", "dossier_file_number": "2026-001",
         "dossier_title": "T"}
        for i in range(9)
    ]
    monkeypatch.setattr(handlers.expense_model, "list_expenses_page",
                        _paged_model(rows))
    served = _walk_tool(handlers.list_expenses, {"limit": 4})
    assert len(served) == 9 and len(set(served)) == 9


def test_a_row_without_a_key_yields_no_cursor_but_still_says_truncated(
    monkeypatch,
):
    """Legacy rows lacking cursor keys return no cursor while still reporting truncated=True."""
    rows = _entries(4)
    rows[0]["id"] = ""
    monkeypatch.setattr(handlers.time_entry_model, "list_time_entries_page",
                        _paged_model(rows))
    payload = handlers.list_time_entries({"limit": 1})
    assert payload["truncated"] is True
    assert payload["next_cursor"] is None


def _hearings(n):
    return [
        {"id": f"h{i:02d}",
         "start_datetime": datetime(2026, 7, 1 + i, 14, 0, tzinfo=UTC),
         "end_datetime": datetime(2026, 7, 1 + i, 15, 0, tzinfo=UTC),
         "title": f"Audience {i}", "hearing_type": "audience",
         "status": "confirmée", "all_day": False, "dossier_id": "d1",
         "dossier_file_number": "2026-001", "dossier_title": "T",
         "location": "", "court": "", "judge": "", "modalite": "présentiel",
         "conference_uri": "", "notes": ""}
        for i in range(n)
    ]


def test_list_hearings_paginates_without_a_composite_index(monkeypatch):
    """list_hearings paginates without composite indexes via range filter on start_datetime + Python tie-break."""
    rows = _hearings(12)
    seen_bounds = []

    def _range(start, end, limit=200):
        seen_bounds.append(start)
        return [h for h in rows if start <= h["start_datetime"] <= end]

    monkeypatch.setattr(handlers.hearing_model, "list_hearings_in_range", _range)
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    served = _walk_tool(
        handlers.list_hearings,
        {"limit": 5, "date_from": "2026-07-01", "date_to": "2026-07-20"},
    )
    assert len(served) == 12 and len(set(served)) == 12
    assert seen_bounds[-1] > seen_bounds[0]


def test_list_hearings_pages_oldest_first(monkeypatch):
    rows = _hearings(4)
    monkeypatch.setattr(
        handlers.hearing_model, "list_hearings_in_range",
        lambda start, end, limit=200: [
            h for h in rows if start <= h["start_datetime"] <= end
        ],
    )
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    first = handlers.list_hearings(
        {"limit": 2, "date_from": "2026-07-01", "date_to": "2026-07-20"})
    assert [h["id"] for h in first["items"]] == ["h00", "h01"]
    second = handlers.list_hearings(
        {"limit": 2, "date_from": "2026-07-01", "date_to": "2026-07-20",
         "cursor": first["next_cursor"]})
    assert [h["id"] for h in second["items"]] == ["h02", "h03"]


def test_hearings_sharing_one_instant_are_not_lost_at_a_page_boundary(
    monkeypatch,
):
    """Python (start, id) comparison preserves exact position across shared-instant tie groups."""
    same = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
    rows = [
        {**_hearings(1)[0], "id": f"tie{i}", "start_datetime": same}
        for i in range(4)
    ]
    monkeypatch.setattr(
        handlers.hearing_model, "list_hearings_in_range",
        lambda start, end, limit=200: [
            h for h in rows if start <= h["start_datetime"] <= end
        ],
    )
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    served = _walk_tool(
        handlers.list_hearings,
        {"limit": 2, "date_from": "2026-07-01", "date_to": "2026-07-20"},
    )
    assert sorted(served) == ["tie0", "tie1", "tie2", "tie3"]


def test_trust_cursor_only_on_the_exact_path(monkeypatch):
    """Only bare account_id returns next_cursor; filtered register queries return next_cursor=None."""
    monkeypatch.setattr(
        handlers.trust_model, "list_transactions_page",
        lambda account_id, cursor=None, limit=25: (
            [{"id": "t9", "sequence": 9, "amount": 100}], "more"),
    )
    exact = handlers.list_trust_transactions({"account_id": "a1", "limit": 1})
    assert exact["next_cursor"] == "more"
    assert exact["truncated"] is True

    monkeypatch.setattr(
        handlers.trust_model, "list_transactions",
        lambda **kw: [
            {"id": f"t{i}", "sequence": i, "amount": 100, "account_id": "a1"}
            for i in range(5)
        ],
    )
    filtered = handlers.list_trust_transactions(
        {"account_id": "a1", "status": "compensée", "limit": 2})
    assert filtered["next_cursor"] is None
    assert filtered["truncated"] is True
    assert [t["sequence"] for t in filtered["transactions"]] == [4, 3]


def test_every_paged_tool_declares_a_cursor_input():
    """Every tool emitting next_cursor must declare cursor in its input schema."""
    # Derived from OUTPUT_SCHEMAS so newly paged tools cannot omit cursor input.
    from mcp.output_schemas import OUTPUT_SCHEMAS

    paged = [
        name for name, schema in OUTPUT_SCHEMAS.items()
        if "next_cursor" in (schema.get("properties") or {})
    ]
    assert len(paged) >= 6, paged
    for name in paged:
        props = tools.TOOLS[name]["input_schema"]["properties"]
        assert "cursor" in props, f"{name} emits next_cursor but takes no cursor"
        assert props["cursor"]["type"] == "string", name


# ── Invoice register ───────────────────────────────────────────────────


def _inv(n, day, status="envoyée", **over):
    doc = {
        "id": f"inv{n:03d}", "invoice_number": f"2026-001-{n:02d}",
        "dossier_id": "d1", "dossier_file_number": "2026-001",
        "dossier_title": "Tremblay c. Lavoie", "client_id": "p1",
        "client_name": "Jean Tremblay",
        "date": datetime(2026, 7, day, tzinfo=UTC),
        "due_date": datetime(2026, 8, day, tzinfo=UTC),
        "status": status,
        "subtotal_fees": 100000, "subtotal_expenses": 0, "subtotal": 100000,
        "gst_rate": 500, "gst_amount": 5000,
        "qst_rate": 9975, "qst_amount": 9975,
        "total": 114975, "retainer_applied": 0, "amount_due": 114975,
        "amount_paid": 0, "paid_date": None,
        "notes": "",
    }
    doc.update(over)
    return doc


def _paged_invoices(rows):
    """Simulate list_invoices_page ordering: date DESC, id ASC."""
    def _page(status_filter=None, date_from=None, date_to=None,
              limit=200, cursor=None):
        sel = [r for r in rows if not status_filter
               or r.get("status") == status_filter]
        sel = sorted(sel, key=lambda r: r["id"])
        sel = sorted(sel, key=lambda r: r["date"], reverse=True)
        values = decode_cursor(cursor)
        if values and len(values) == 2:
            md, mi = values[0], values[1]
            sel = [r for r in sel
                   if r["date"] < md or (r["date"] == md and r["id"] > mi)]
        window = sel[:limit]
        nxt = encode_cursor([window[-1]["date"], window[-1]["id"]]) \
            if len(sel) > limit else None
        return window, nxt
    return _page


def test_list_invoices_pages_newest_first_without_loss(monkeypatch):
    rows = [_inv(i, i + 1) for i in range(12)]
    monkeypatch.setattr(handlers.invoice_model, "list_invoices_page",
                        _paged_invoices(rows))
    served = _walk_tool(handlers.list_invoices, {"limit": 5})
    assert len(served) == 12 and len(set(served)) == 12
    first = handlers.list_invoices({"limit": 3})
    assert [r["date"] for r in first["items"]] == [
        "2026-07-12", "2026-07-11", "2026-07-10"]


def test_invoices_sharing_a_date_survive_a_page_boundary(monkeypatch):
    """Invoice cursor pagination handles mixed ordering (date DESC, id ASC) across shared-date ties."""
    rows = [_inv(i, 15) for i in range(5)]
    monkeypatch.setattr(handlers.invoice_model, "list_invoices_page",
                        _paged_invoices(rows))
    served = _walk_tool(handlers.list_invoices, {"limit": 2})
    assert served == ["inv000", "inv001", "inv002", "inv003", "inv004"]


def test_dossier_scoped_branch_pages_in_python(monkeypatch):
    """Dossier-scoped invoice queries page in Python using the same cursor format."""
    rows = [_inv(i, i + 1) for i in range(7)]

    def _must_not_run(**kw):
        raise AssertionError("dossier branch must not hit list_invoices_page")

    monkeypatch.setattr(handlers.invoice_model, "list_invoices_page", _must_not_run)
    monkeypatch.setattr(handlers.invoice_model, "list_invoices",
                        lambda **kw: list(rows))
    served = _walk_tool(handlers.list_invoices, {"dossier_id": "d1", "limit": 3})
    assert len(served) == 7 and len(set(served)) == 7


def test_status_group_impayee_runs_two_queries_never_an_in_filter(monkeypatch):
    """impayee filter runs two equality queries rather than an unindexed `in` + order_by."""
    calls = []
    rows = [_inv(0, 1, "envoyée"), _inv(1, 2, "en_retard"),
            _inv(2, 3, "payée"), _inv(3, 4, "brouillon")]

    def _page(status_filter=None, **kw):
        calls.append(status_filter)
        sel = [r for r in rows if r["status"] == status_filter]
        return sel, None

    monkeypatch.setattr(handlers.invoice_model, "list_invoices_page", _page)
    payload = handlers.list_invoices({"status_group": "impayée"})
    assert sorted(calls) == ["en_retard", "envoyée"]
    assert {r["status"] for r in payload["items"]} == {"envoyée", "en_retard"}


def test_status_and_status_group_are_mutually_exclusive(monkeypatch):
    with pytest.raises(tools.ToolArgumentError, match="mutually exclusive"):
        handlers.list_invoices({"status": "payée", "status_group": "impayée"})


def test_the_unpaid_pair_matches_the_billing_snapshot_definition():
    """Unpaid invoice status pair matches invoice.balance_of / _ISSUED_STATUSES used by get_outstanding_total."""
    from models import invoice as imod

    assert imod._ISSUED_STATUSES == ("envoyée", "en_retard")
    assert handlers._INVOICE_UNPAID == imod._ISSUED_STATUSES


def test_outstanding_reconciles_to_the_cent(monkeypatch):
    """Outstanding total sums balance_cents (not frozen issuance amount_due)."""
    rows = [_inv(0, 1, "envoyée", amount_due=114975),
            _inv(1, 2, "en_retard", amount_due=200000, amount_paid=50000),
            _inv(2, 3, "payée", amount_due=50000)]
    monkeypatch.setattr(
        handlers.invoice_model, "list_invoices_page",
        lambda status_filter=None, **kw: (
            [r for r in rows if r["status"] == status_filter], None),
    )
    register = handlers.list_invoices({"status_group": "impayée", "limit": 50})
    total = sum(r["balance_cents"] for r in register["items"])

    # Real get_outstanding_total (no stub): snapshot sums its own lines directly.
    monkeypatch.setattr(handlers.invoice_model, "list_invoices",
                        lambda **kw: list(rows))
    monkeypatch.setattr(handlers.time_entry_model, "get_unbilled_totals",
                        lambda: {"hours": 0.0, "amount": 0})
    monkeypatch.setattr(handlers.expense_model, "get_filtered_expense_totals",
                        lambda **kw: {"amount": 0})
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page",
                        lambda **kw: ([], None))
    snapshot = handlers.get_billing_snapshot({})
    assert total == snapshot["outstanding_cents"] == 264975


def test_payment_basis_never_reads_silence_as_payment(monkeypatch):
    unrecorded = _inv(0, 1, "payée", amount_paid=0)
    recorded = _inv(1, 2, "envoyée", amount_paid=50000)
    monkeypatch.setattr(
        handlers.invoice_model, "list_invoices_page",
        lambda **kw: ([unrecorded, recorded], None))
    items = {r["id"]: r for r in handlers.list_invoices({})["items"]}
    assert items["inv000"]["payment_basis"] == "none"
    assert items["inv000"]["balance_cents"] == 114975
    assert items["inv001"]["payment_basis"] == "recorded"
    assert items["inv001"]["balance_cents"] == 114975 - 50000


def test_amount_due_stays_the_frozen_issuance_figure(monkeypatch):
    paid = _inv(0, 1, "payée", amount_paid=114975)
    monkeypatch.setattr(handlers.invoice_model, "list_invoices_page",
                        lambda **kw: ([paid], None))
    row = handlers.list_invoices({})["items"][0]
    assert row["amount_due_cents"] == 114975
    assert row["balance_cents"] == 0


def test_get_invoice_returns_lines_and_checks_the_subtotal(monkeypatch):
    items = [
        {"id": "l1", "type": "fee", "source_id": "t1",
         "date": datetime(2026, 7, 2, tzinfo=UTC),
         "description": "Rédaction de la mise en demeure", "hours": 2.0,
         "rate": 30000, "amount": 60000, "taxable": True},
        {"id": "l2", "type": "expense", "source_id": "x1",
         "date": datetime(2026, 7, 3, tzinfo=UTC),
         "description": "Frais d'huissier", "hours": None,
         "rate": None, "amount": 40000, "taxable": True},
    ]
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_with_items",
                        lambda i: (_inv(0, 1), items))
    payload = handlers.get_invoice({"invoice_id": "inv000"})
    assert payload["found"] is True
    inv = payload["invoice"]
    assert inv["subtotal_matches_line_items"] is True
    assert inv["line_items_total_cents"] == 100000
    assert inv["warnings"] == []
    assert inv["line_items"][0]["description"] == "Rédaction de la mise en demeure"
    assert inv["line_items"][1]["rate_cents"] is None
    assert inv["line_items"][1]["hours"] is None
    assert inv["gst_rate_display"].startswith("5")


def test_get_invoice_flags_a_subtotal_that_does_not_add_up(monkeypatch):
    items = [{"id": "l1", "type": "fee", "source_id": "", "date": None,
              "description": "X", "hours": None, "rate": None,
              "amount": 999, "taxable": True}]
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_with_items",
                        lambda i: (_inv(0, 1), items))
    inv = handlers.get_invoice({"invoice_id": "inv000"})["invoice"]
    assert inv["subtotal_matches_line_items"] is False


def test_empty_lines_on_a_non_zero_invoice_is_reported_as_a_read_failure(
    monkeypatch,
):
    """Empty line items on a non-zero invoice signal a subcollection read failure, not empty data."""
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_with_items",
                        lambda i: (_inv(0, 1), []))
    inv = handlers.get_invoice({"invoice_id": "inv000"})["invoice"]
    assert inv["warnings"] and "n'ont pas pu être lus" in inv["warnings"][0]


def test_get_invoice_unknown_id_is_found_false(monkeypatch):
    monkeypatch.setattr(handlers.invoice_model, "get_invoice_with_items",
                        lambda i: (None, []))
    payload = handlers.get_invoice({"invoice_id": "nope"})
    assert payload == {"found": False, "invoice_id": "nope"}


def test_invoice_status_enum_tracks_the_model():
    from models import invoice as imod

    assert (tools.TOOLS["list_invoices"]["input_schema"]["properties"]
            ["status"]["enum"] == list(imod.VALID_STATUSES))


def test_the_two_outstanding_definitions_deliberately_disagree():
    """get_dossier.summaries.invoices deliberately sums `total` while billing snapshot sums `amount_due`."""
    import inspect
    from models import invoice as imod

    summary_src = inspect.getsource(imod.get_invoice_summary)
    assert 'inv.get("total", 0)' in summary_src
    assert "amount_due" not in summary_src
    assert '"annulée"' in summary_src
    description = tools.TOOLS["list_invoices"]["description"]
    assert "ne concordent pas à dessein" in description


# ── Cabinet-wide search ────────────────────────────────────────────────


def _note(nid, *, dossier_id="", title="Note", content="", pinned=False,
          created_day=1, **over):
    doc = {
        "id": nid, "dossier_id": dossier_id,
        "dossier_file_number": "2026-001" if dossier_id else "",
        "dossier_title": "Tremblay" if dossier_id else "",
        "title": title, "content": content, "category": "recherche",
        "pinned": pinned, "is_analyse": False,
        "created_at": datetime(2026, 7, created_day, tzinfo=UTC),
        "updated_at": datetime(2026, 7, created_day, tzinfo=UTC),
    }
    doc.update(over)
    return doc


@pytest.fixture()
def notes_world(monkeypatch):
    corpus = [
        _note("n-gen", title="Veille", created_day=1),
        _note("n-oliv", dossier_id="d27", created_day=2,
              title="Recherche — Éléments constitutifs de la faute de Solo "
                    "inc. et d'Olivares"),
        _note("n-other", dossier_id="d9", created_day=3, title="Appel"),
    ]

    def _list(dossier_id=None, category=None, search=None,
              include_analyse=False, **kw):
        rows = list(corpus)
        if dossier_id:
            rows = [n for n in rows if n["dossier_id"] == dossier_id]
        if search:
            q = search.lower()
            rows = [n for n in rows
                    if q in n["title"].lower() or q in n["content"].lower()]
        return rows

    monkeypatch.setattr(handlers.note_model, "list_notes", _list)
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    return corpus


def test_the_olivares_criterion(notes_world):
    payload = handlers.list_notes({"query": "Olivares", "scope": "cabinet"})
    assert [n["id"] for n in payload["items"]] == ["n-oliv"]
    assert payload["scope"] == "cabinet"
    assert payload["items"][0]["dossier_id"] == "d27"
    assert payload["items"][0]["dossier_file_number"] == "2026-001"


def test_the_default_call_is_unchanged(notes_world):
    payload = handlers.list_notes({})
    assert [n["id"] for n in payload["items"]] == ["n-gen"]
    assert payload["scope"] == "general"
    assert payload["next_cursor"] is None
    assert payload["truncated"] is False


def test_a_dossier_id_still_means_that_dossier(notes_world):
    payload = handlers.list_notes({"dossier_id": "d27"})
    assert [n["id"] for n in payload["items"]] == ["n-oliv"]
    assert payload["scope"] == "dossier"


def test_cabinet_returns_every_note_including_general(notes_world):
    payload = handlers.list_notes({"scope": "cabinet"})
    assert {n["id"] for n in payload["items"]} == {"n-gen", "n-oliv", "n-other"}


def test_every_contradiction_is_refused_never_resolved(notes_world):
    cases = [
        ({"scope": "cabinet", "dossier_id": "d1"}, "contradicts"),
        ({"scope": "general", "dossier_id": "d1"}, "contradicts"),
        ({"scope": "dossier"}, "is required to search one dossier"),
        ({"scope": "bogus"}, "must be one of"),
        ({"scope": "cabinet", "cursor": "x", "offset": 5}, "never both"),
        ({"cursor": "x"}, "only available"),
        ({"dossier_status": "actif"}, "only applies"),
    ]
    for args, fragment in cases:
        with pytest.raises(tools.ToolArgumentError, match=fragment):
            handlers.list_notes(args)


def test_cabinet_paging_walks_everything_once(monkeypatch):
    corpus = [_note(f"n{i:02d}", dossier_id="d1", created_day=(i % 28) + 1)
              for i in range(14)]
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(corpus))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    served, cursor, guard = [], None, 0
    while True:
        guard += 1
        assert guard < 30
        args = {"scope": "cabinet", "limit": 5}
        if cursor:
            args["cursor"] = cursor
        payload = handlers.list_notes(args)
        served.extend(n["id"] for n in payload["items"])
        cursor = payload["next_cursor"]
        if not cursor:
            break
    assert len(served) == 14 and len(set(served)) == 14


def test_pinning_a_note_between_pages_cannot_shift_the_page(monkeypatch):
    """Cabinet scope pages on immutable (created_at, id) so toggling `pinned` cannot shift pages."""
    corpus = [_note(f"n{i:02d}", dossier_id="d1", created_day=i + 1)
              for i in range(6)]
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(corpus))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    first = handlers.list_notes({"scope": "cabinet", "limit": 3})
    corpus[-1]["pinned"] = True
    second = handlers.list_notes(
        {"scope": "cabinet", "limit": 3, "cursor": first["next_cursor"]})
    served = [n["id"] for n in first["items"]] + [n["id"] for n in second["items"]]
    assert len(served) == 6 and len(set(served)) == 6


def test_dossier_status_costs_one_query_never_one_per_row(monkeypatch):
    corpus = [_note(f"n{i}", dossier_id=f"d{i}", created_day=i + 1)
              for i in range(5)]
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(corpus))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    calls = []

    def _all(status_filter=None, **kw):
        calls.append(status_filter)
        return [{"id": "d1"}, {"id": "d3"}]

    def _paged_must_not_run(**kw):
        raise AssertionError(
            "the dossier universe must be read COMPLETE, not one page deep: "
            "a discarded next_cursor drops every row past the 200th dossier"
        )

    monkeypatch.setattr(handlers.dossier_model, "list_dossiers", _all)
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers_page",
                        _paged_must_not_run)
    payload = handlers.list_notes({"scope": "cabinet", "dossier_status": "actif"})
    assert calls == ["actif"]
    assert {n["id"] for n in payload["items"]} == {"n1", "n3"}
    assert payload["dossier_status_matched"] == 2


def test_the_analyse_note_stays_visible_on_every_scope(monkeypatch):
    seen = []

    def _list(dossier_id=None, include_analyse=False, **kw):
        seen.append(include_analyse)
        return []

    monkeypatch.setattr(handlers.note_model, "list_notes", _list)
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    handlers.list_notes({})
    handlers.list_notes({"dossier_id": "d1"})
    handlers.list_notes({"scope": "cabinet"})
    assert seen == [True, True, True]


# ── list_documents dossier_id guard ────────────────────────────────────


def _doc(did, dossier_id="d1", **over):
    doc = {
        "id": did, "dossier_id": dossier_id,
        "dossier_file_number": "2026-001", "dossier_title": "Tremblay",
        "display_name": "Jugement.pdf", "category": "jugement",
        "file_type": "application/pdf", "file_size": 1024, "version": 1,
        "folder_id": None, "document_date": None, "description": "",
        "tags": [], "created_at": datetime(2026, 7, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 7, 1, tzinfo=UTC),
    }
    doc.update(over)
    return doc


def test_documents_still_demand_a_dossier_id_outside_cabinet(monkeypatch):
    """Non-cabinet list_documents requires dossier_id in the handler so omitted ids never trigger firm-wide scans."""
    monkeypatch.setattr(handlers.document_model, "list_documents",
                        lambda **kw: [])
    with pytest.raises(tools.ToolArgumentError, match="required"):
        handlers.list_documents({})
    assert "required" not in tools.TOOLS["list_documents"]["input_schema"]


def test_documents_cabinet_scope_spans_dossiers(monkeypatch):
    corpus = [_doc("x1", "d1"), _doc("x2", "d2")]
    monkeypatch.setattr(handlers.document_model, "list_documents",
                        lambda **kw: list(corpus))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    payload = handlers.list_documents({"scope": "cabinet"})
    assert {d["id"] for d in payload["items"]} == {"x1", "x2"}
    assert payload["scope"] == "cabinet"
    # folder_path is '' firm-wide to avoid N+1 folder queries.
    assert all(d["folder_path"] == "" for d in payload["items"])
    assert payload["items"][0]["dossier_id"] in {"d1", "d2"}


def test_documents_refuse_a_folder_across_the_firm(monkeypatch):
    with pytest.raises(tools.ToolArgumentError, match="no meaning across"):
        handlers.list_documents({"scope": "cabinet", "folder_id": "f1"})


def test_document_query_is_metadata_only_and_says_so():
    description = tools.TOOLS["list_documents"]["description"]
    assert "MÉTADONNÉES" in description
    assert "jamais le texte" in description


def test_document_query_names_exactly_the_fields_the_model_searches():
    """Document query description tracks the exact fields searched by models/document.py."""
    import pathlib
    import re as _re

    source = (pathlib.Path(__file__).resolve().parent.parent.parent / "models"
              / "document.py").read_text(encoding="utf-8")
    start = source.index("searchable = \" \".join([")
    snippet = source[start:source.index("]).lower()", start)]
    searched = set(_re.findall(r'\.get\("(\w+)"', snippet))
    spoken = {
        "display_name": "nom", "filename": "fichier",
        "analyse": "résumé d'analyse", "resume": "résumé d'analyse",
        "notes_internes": "notes_internes", "genere_depuis": "genere_depuis",
        "tags": "tags",
    }
    assert {"display_name", "tags"} <= searched
    assert searched <= set(spoken), searched - set(spoken)
    description = tools.TOOLS["list_documents"]["description"]
    for field in searched:
        assert spoken[field] in description, field
    assert "filename, description, tags" not in description
    query = tools.TOOLS["list_documents"]["input_schema"]["properties"]["query"]
    assert "description and tags" not in query["description"]


def test_offset_is_refused_in_cabinet_scope_not_silently_dropped():
    """Non-zero offset is refused in cabinet scope rather than silently dropped."""
    for tool in (handlers.list_notes, handlers.list_documents):
        with pytest.raises(tools.ToolArgumentError, match="does not page"):
            tool({"scope": "cabinet", "offset": 3})
        tool({"scope": "cabinet", "offset": 0})


def test_an_undated_row_does_not_strand_the_tail(monkeypatch):
    """Undated rows sort to the floor without stranding subsequent pages."""
    corpus = [_note(f"u{i:02d}", dossier_id="d1") for i in range(8)]
    for n in corpus:
        n["created_at"] = None
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: list(corpus))
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    served, cursor, guard = [], None, 0
    while True:
        guard += 1
        assert guard < 20
        args = {"scope": "cabinet", "limit": 3}
        if cursor:
            args["cursor"] = cursor
        payload = handlers.list_notes(args)
        served.extend(n["id"] for n in payload["items"])
        cursor = payload["next_cursor"]
        if not cursor:
            assert payload["truncated"] is False, (
                "truncated with no cursor = a tail nobody can reach")
            break
    assert len(served) == 8 and len(set(served)) == 8


def test_an_empty_dossier_filter_is_explained_not_asserted(monkeypatch):
    """Dossier-filtered empty results expose dossier_status_matched=0 to distinguish from read errors."""
    monkeypatch.setattr(handlers.note_model, "list_notes",
                        lambda **kw: [_note("n1", dossier_id="d1")])
    monkeypatch.setattr(handlers.dossier_model, "get_dossiers_bulk", lambda ids: {})
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers", lambda **kw: [])
    payload = handlers.list_notes({"scope": "cabinet", "dossier_status": "actif"})
    assert payload["items"] == []
    assert payload["dossier_status_matched"] == 0
    monkeypatch.setattr(handlers.dossier_model, "list_dossiers",
                        lambda **kw: [{"id": "d1"}])
    assert handlers.list_notes({"scope": "cabinet"})["dossier_status_matched"] is None


def test_dossier_status_enum_tracks_the_model():
    """dossier_status enum tracks the model so unknown statuses are not silently dropped."""
    from models import dossier as dmod

    assert tools._DOSSIER_STATUSES == list(dmod.VALID_STATUSES)


def test_tool_titles_do_not_claim_a_single_dossier():
    """Firm-wide search tool titles avoid claiming single-dossier scope."""
    for name in ("list_notes", "list_documents"):
        assert "d'un dossier" not in tools.TOOLS[name]["title"], name


# ── Coverage report ────────────────────────────────────────────────────


def _cov_dossier(did="d1", **over):
    doc = {
        "id": did, "file_number": f"2026-{did[-1]}01", "title": "T",
        "status": "actif", "forum_type": "judiciaire",
        "tribunal": "Cour supérieure",
        "court_file_number": "500-05-123456-241",
        "action": "REC-01", "valeur": 100000,
        "opposing_parties": [], "significations": [], "client_ids": [],
        "prescription_type": "3_ans",
        "prescription_date": datetime(2030, 1, 1, tzinfo=UTC),
        "prescription_events": [], "prise_action_date": None,
    }
    doc.update(over)
    return doc


@pytest.fixture()
def cov(monkeypatch):
    """Only the reads get_coverage_report performs."""
    state = {
        "dossiers": [_cov_dossier()],
        "protocols": [{"dossier_id": "d1", "protocol_type": "cs_ordinaire",
                       "status": "actif"}],
        "parties": {},
        "tasks": [],
    }
    monkeypatch.setattr(
        handlers.dossier_model, "list_dossiers",
        lambda status_filter=None, **kw: [
            d for d in state["dossiers"]
            if not status_filter or d.get("status") == status_filter
        ],
    )
    monkeypatch.setattr(handlers.protocol_model, "list_protocols",
                        lambda **kw: list(state["protocols"]))
    monkeypatch.setattr(handlers.protocol_model, "regime_mismatch",
                        lambda ptype, d: False)
    monkeypatch.setattr(handlers.partie_model, "get_parties_bulk",
                        lambda ids: dict(state["parties"]))
    monkeypatch.setattr(handlers.task_model, "list_tasks_by_status",
                        lambda st, **kw: [t for t in state["tasks"]
                                          if t.get("status") == st])
    return state


def test_a_clean_firm_reports_nothing(cov):
    payload = handlers.get_coverage_report({})
    assert payload["items"] == []
    assert payload["summary"]["manquements"] == 0
    assert payload["scope"]["dossiers_examined"] == 1
    assert payload["data_completeness"]["protocol_index_complete"] is True


def test_the_2026_007_case_a_linked_instance_without_a_protocol(cov):
    cov["dossiers"] = [_cov_dossier("d7")]
    cov["protocols"] = [{"dossier_id": "dX", "protocol_type": "cs_ordinaire",
                         "status": "actif"}]
    payload = handlers.get_coverage_report({})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert "PROTO_ABSENT" in codes
    assert payload["summary"]["manquements"] >= 1


def test_the_2026_027_case_two_defendants_and_an_empty_register(cov):
    cov["dossiers"] = [_cov_dossier(
        "d2", opposing_parties=[{"id": "a1"}, {"id": "a2"}], significations=[])]
    payload = handlers.get_coverage_report({})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert "SIGN_ABSENTE" in codes


def test_a_failed_protocol_read_suppresses_the_protocol_checks(cov):
    """Protocol read failure suppresses PROTO_ABSENT checks to prevent false compliance alerts."""
    cov["dossiers"] = [_cov_dossier("d1"), _cov_dossier("d2")]
    cov["protocols"] = []
    payload = handlers.get_coverage_report({})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert "PROTO_ABSENT" not in codes
    assert "PROTO_REGIME" not in codes
    assert set(payload["scope"]["checks_skipped"]) >= {"PROTO_ABSENT", "PROTO_REGIME"}
    assert payload["data_completeness"]["protocol_index_complete"] is False


def test_a_failed_contact_read_never_accuses_a_client(cov):
    """Contact read failure suppresses client KYC alerts."""
    cov["dossiers"] = [_cov_dossier("d1", client_ids=["p1"])]
    cov["parties"] = {}
    payload = handlers.get_coverage_report({})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert not ({"CONFLIT_NON_VERIFIE", "IDENTITE_NON_VERIFIEE",
                 "CLIENT_INTROUVABLE"} & codes)
    assert payload["data_completeness"]["kyc_checked"] is False
    assert payload["data_completeness"]["kyc_reason"]


def test_the_deontological_checks_fire_when_the_contacts_read(cov):
    cov["dossiers"] = [_cov_dossier("d1", client_ids=["p1"])]
    cov["parties"] = {"p1": {"identity_verified": "non_vérifié",
                             "conflict_check": "non_vérifié"}}
    payload = handlers.get_coverage_report({})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert {"CONFLIT_NON_VERIFIE", "IDENTITE_NON_VERIFIEE"} <= codes
    assert payload["data_completeness"]["kyc_checked"] is True


def test_the_ghost_task_on_a_closed_dossier_surfaces_cross_scope(cov):
    cov["dossiers"] = [_cov_dossier("d1"),
                       _cov_dossier("d12", status="fermé")]
    cov["tasks"] = [{"id": "t1", "status": "à_faire", "dossier_id": "d12"}]
    payload = handlers.get_coverage_report({})
    assert all(i["dossier_id"] != "d12" for i in payload["items"])
    cross = {f["code"]: f for f in payload["cross_scope_findings"]}
    assert "TACHE_OUVERTE_DOSSIER_FERME" in cross
    assert cross["TACHE_OUVERTE_DOSSIER_FERME"]["dossier_id"] == "d12"


def test_no_false_positive_on_a_closed_dossier_under_the_active_filter(cov):
    cov["dossiers"] = [_cov_dossier("d12", status="fermé",
                                    court_file_number="", valeur=None)]
    payload = handlers.get_coverage_report({})
    assert payload["items"] == []
    assert payload["scope"]["dossiers_examined"] == 0


def test_checks_narrowing_is_declared_not_silent(cov):
    cov["dossiers"] = [_cov_dossier("d1", valeur=None, court_file_number="")]
    payload = handlers.get_coverage_report({"checks": ["VALEUR_ABSENTE"]})
    codes = {f["code"] for i in payload["items"] for f in i["findings"]}
    assert codes == {"VALEUR_ABSENTE"}
    assert "NO_COUR_ABSENT" in payload["scope"]["checks_skipped"]
    assert payload["scope"]["checks_run"] == ["VALEUR_ABSENTE"]


def test_the_report_never_promises_the_connector_will_fix_it(cov):
    """Coverage report descriptions stay accurate about connector vs app actions."""
    cov["dossiers"] = [_cov_dossier("d1", valeur=None, court_file_number="")]
    payload = handlers.get_coverage_report({})
    details = [f["detail"] for i in payload["items"] for f in i["findings"]]
    assert details
    description = tools.TOOLS["get_coverage_report"]["description"]
    assert "inscrit seulement identité/conflit PRÉSUMÉ" in description
    assert "jusqu'à confirmation à l'écran" in description
    assert "à l'app" in description
    assert "never verifies an identity or a conflict" not in description
    assert "cannot create a protocol" not in description


def test_the_report_names_the_connector_path_beside_the_application(cov):
    """Coverage details and handler docs state connector tools alongside application paths."""
    description = tools.TOOLS["get_coverage_report"]["description"]
    assert "dit quoi faire à l'app et nomme l'outil" in description
    for tool in ("create_protocol", "record_signification"):
        assert tool in description, tool

    cov["dossiers"] = [_cov_dossier("d1"),
                       _cov_dossier("d12", status="fermé")]
    cov["tasks"] = [{"id": "t1", "status": "à_faire", "dossier_id": "d12"}]
    payload = handlers.get_coverage_report({})
    cross = {f["code"]: f for f in payload["cross_scope_findings"]}
    detail = cross["TACHE_OUVERTE_DOSSIER_FERME"]["detail"]
    assert detail.index("dans l'application") < detail.index("complete_task")
    assert "set_dossier_status" in detail


def test_the_codes_enum_is_derived_from_the_running_checks():
    """Coverage codes enum derives directly from mcp.coverage checks."""
    from mcp import coverage as cov_mod

    enum = tools.TOOLS["get_coverage_report"]["input_schema"]["properties"]["checks"]["items"]["enum"]
    assert enum == list(cov_mod.ALL_CODES)


# ── complete_task ──────────────────────────────────────────────────────


def _ct_task(status="à_faire", **over):
    doc = {
        "id": "t1", "title": "Produire la réponse", "description": "Corps",
        "status": status, "priority": "normale", "category": "rédaction",
        "dossier_id": "d1", "dossier_file_number": "2026-001",
        "dossier_title": "Tremblay", "due_date": None, "completed_date": None,
        "related_note_id": None,
    }
    doc.update(over)
    return doc


@pytest.fixture()
def ct(monkeypatch, bumps):
    state = {"task": _ct_task(), "updated": None, "protocol": None}

    def _update(task_id, data, *, expected_etag=None):
        state["updated"] = dict(data)
        state["expected_etag"] = expected_etag
        return {**state["task"], **data}, []

    monkeypatch.setattr(handlers.task_model, "get_task",
                        lambda i: dict(state["task"]) if state["task"] else None)
    monkeypatch.setattr(handlers.task_model, "get_task_strict",
                        lambda i: dict(state["task"]) if state["task"] else None)
    monkeypatch.setattr(handlers.task_model, "update_task", _update)
    monkeypatch.setattr(handlers.task_model, "_validate", lambda d: [])
    _stub_dossier_reads(monkeypatch,
                        lambda i: {"id": "d1", "status": "actif",
                                   "file_number": "2026-001", "title": "T"})
    monkeypatch.setattr(handlers.protocol_model, "get_protocol_for_dossier",
                        lambda did, active_only=True: state["protocol"])
    monkeypatch.setattr(handlers.protocol_model, "get_protocol",
                        lambda pid: state["protocol"])

    def _forbidden(*a, **k):
        raise AssertionError(
            "toggle_task_complete is a FOUR-state toggle: it sends annulee "
            "back to a_faire, silently un-cancelling a cancelled task"
        )

    monkeypatch.setattr(handlers.task_model, "toggle_task_complete", _forbidden)
    return state


def test_complete_task_closes_and_bumps_once(ct, bumps):
    ct["task"] = _ct_task(etag="e-lu")
    payload = handlers.complete_task({"task_id": "t1"})
    assert payload["completed"] is True
    assert ct["updated"] == {"status": "terminée"}
    assert ct["expected_etag"] == "e-lu"
    assert payload["entity"]["status"] == "terminée"
    assert payload["entity"]["previous_status"] == "à_faire"
    assert bumps["bump"] == ["dossier:d1"]
    assert bumps["tombstone"] == []
    assert payload["already_completed"] is False


def test_toggle_task_complete_is_never_called(ct):
    handlers.complete_task({"task_id": "t1", "status": "annulée"})
    assert ct["updated"] == {"status": "annulée"}


def test_a_task_already_in_that_state_writes_nothing(ct, bumps):
    ct["task"] = _ct_task("terminée")
    payload = handlers.complete_task({"task_id": "t1"})
    assert payload["already_completed"] is True
    assert ct["updated"] is None
    assert bumps["bump"] == []
    assert any("déjà le statut" in w for w in payload["warnings"])


def test_the_other_terminal_state_is_refused_not_rewritten(ct):
    ct["task"] = _ct_task("annulée")
    with pytest.raises(tools.ToolArgumentError, match="annulée"):
        handlers.complete_task({"task_id": "t1", "status": "terminée"})
    assert ct["updated"] is None


@pytest.mark.parametrize("closed", ["terminée", "annulée"])
def test_a_closed_task_is_never_put_back_en_cours(ct, bumps, closed):
    """complete_task refuses reopening closed tasks and directs callers to reopen_task."""
    ct["task"] = _ct_task(closed)
    with pytest.raises(tools.ToolArgumentError, match="reopen_task"):
        handlers.complete_task({"task_id": "t1", "status": "en_cours"})
    assert ct["updated"] is None
    assert bumps["bump"] == []


def test_an_open_task_may_still_be_put_en_cours(ct):
    ct["task"] = _ct_task("à_faire")
    payload = handlers.complete_task({"task_id": "t1", "status": "en_cours"})
    assert ct["updated"] == {"status": "en_cours"}
    assert payload["entity"]["status"] == "en_cours"


def test_a_faire_is_refused(ct):
    with pytest.raises(tools.ToolArgumentError, match="status"):
        handlers.complete_task({"task_id": "t1", "status": "à_faire"})
    assert ct["updated"] is None


def test_an_unknown_task_is_refused_explicitly(ct):
    ct["task"] = None
    with pytest.raises(tools.ToolArgumentError, match="introuvable"):
        handlers.complete_task({"task_id": "nope"})


def test_the_cascade_is_verified_not_predicted(ct, bumps):
    """Protocol step cascade is verified by post-write re-read rather than predicted."""
    ct["protocol"] = {
        "id": "p1", "status": "actif",
        "steps": [{"id": "s1", "title": "Réponse", "status": "à_venir",
                   "linked_task_id": "t1"}],
    }
    payload = handlers.complete_task({"task_id": "t1"})
    effect = payload["protocol_step_effect"]
    assert effect["linked_step_found"] is True
    assert effect["step_id"] == "s1"
    assert effect["step_status_before"] == "à_venir"
    assert effect["step_status_after"] == "à_venir"
    assert "changé d'état" in effect["note"]


def test_closing_the_whole_protocol_is_warned_about_by_name(ct):
    ct["protocol"] = {
        "id": "p1", "status": "complété",
        "steps": [{"id": "s1", "title": "Réponse", "status": "complété",
                   "linked_task_id": "t1"}],
    }
    payload = handlers.complete_task({"task_id": "t1"})
    assert payload["protocol_step_effect"]["protocol_closed"] is True
    assert any("PROTOCOLE ENTIER" in w for w in payload["warnings"])


def test_a_general_task_never_looks_for_a_protocol(ct, bumps):
    ct["task"] = _ct_task(dossier_id="")
    payload = handlers.complete_task({"task_id": "t1"})
    effect = payload["protocol_step_effect"]
    assert effect["checked"] is False
    assert effect["linked_step_found"] is False
    assert bumps["bump"] == ["general"]


def test_a_completion_note_is_stamped_and_appended(ct):
    handlers.complete_task(
        {"task_id": "t1", "completion_note": "Déposée au greffe."})
    desc = ct["updated"]["description"]
    assert desc.startswith("Corps")
    assert "Complétée par Claude le" in desc
    assert "Déposée au greffe." in desc


def test_a_note_that_would_truncate_is_refused(ct):
    """update_task refuses notes exceeding 2000 chars rather than letting _sanitize_data truncate stored text."""
    with pytest.raises(tools.ToolArgumentError, match="2000"):
        handlers.complete_task({"task_id": "t1", "completion_note": "x" * 2100})
    assert ct["updated"] is None


def test_a_document_the_model_would_refuse_is_refused_before_the_write(
    ct, monkeypatch,
):
    """Handler validates merged task preview before write so legacy invalid categories report clear refusals."""
    monkeypatch.setattr(handlers.task_model, "_validate",
                        lambda d: ["Catégorie invalide."])
    with pytest.raises(tools.ToolArgumentError, match="Catégorie invalide"):
        handlers.complete_task({"task_id": "t1"})
    assert ct["updated"] is None


def test_a_ctag_failure_still_reports_the_write_as_committed(ct, monkeypatch):
    def _boom(_name):
        raise RuntimeError("boom")

    monkeypatch.setattr(handlers, "bump_ctag", _boom)
    payload = handlers.complete_task({"task_id": "t1"})
    assert payload["completed"] is True
    assert payload["ctag_bumped"] is False
    assert any("Ne pas réessayer" in w for w in payload["warnings"])


def test_idempotent_writes_are_declared_per_tool():
    """idempotentHint matches per-tool behavior across creators, no-op edits, and phase reclassifiers."""
    descriptors = {d["name"]: d for d in tools.list_tool_descriptors()}
    for name in tools.WRITE_TOOLS:
        expected = name in _IDEMPOTENT_WRITES
        assert descriptors[name]["annotations"]["idempotentHint"] is expected, name


def test_task_row_prorogue_une_echeance_de_fin_de_semaine():
    """Weekend due dates prorogue to next juridical day before marking overdue."""
    saturday = {"id": "t", "status": "à_faire",
                "due_date": datetime(2026, 7, 18, tzinfo=UTC)}
    assert handlers._task_row(saturday, today=date(2026, 7, 19))["is_overdue"] is False
    assert handlers._task_row(saturday, today=date(2026, 7, 20))["is_overdue"] is False
    assert handlers._task_row(saturday, today=date(2026, 7, 21))["is_overdue"] is True


def test_derive_step_status_prorogue_une_echeance_de_fin_de_semaine():
    saturday = datetime(2026, 7, 18, tzinfo=UTC)
    assert handlers.derive_step_status(
        "à_venir", saturday, today=date(2026, 7, 20)) != "en_retard"
    assert handlers.derive_step_status(
        "à_venir", saturday, today=date(2026, 7, 21)) == "en_retard"


def _phased_tools() -> list[str]:
    """Derived list of phased tools from the registry."""
    return [
        name for name, spec in tools.TOOLS.items()
        if "phase" in spec["input_schema"].get("properties", {})
    ]


def test_phase_enums_are_derived_from_the_pure_module():
    """Phase enums derive directly from utils/phases.py."""
    from utils import phases as phases_mod

    phased = _phased_tools()
    assert len(phased) >= 5, phased
    expected_phases = [c for c in phases_mod.VALID_PHASES if c]
    expected_sous = [c for c in phases_mod.VALID_SOUS_PHASES if c]
    for tool in phased:
        schema = tools.TOOLS[tool]["input_schema"]
        props = schema["properties"]
        assert props["phase"]["enum"] == expected_phases, tool
        assert props["sous_phase"]["enum"] == expected_sous, tool
        assert "phase" not in schema.get("required", []), tool
        assert "sous_phase" not in schema.get("required", []), tool
        assert props["phase"]["description"], tool
        assert props["sous_phase"]["description"], tool


def test_every_phased_tool_says_what_omitting_the_pair_does():
    """Every phased tool states what omitting phase/sous_phase does."""
    import inspect

    by_prefix = {
        "create_": tools._PHASE_OMIT_UNCLASSIFIED,
        "add_": tools._PHASE_OMIT_UNCLASSIFIED,
        "update_": tools._PHASE_OMIT_KEPT,
    }
    clauses = set(by_prefix.values())
    own = {
        "update_task":
            "Omettre les deux clés de phase laisse le classement intact",
        "update_time_entry":
            "Omettre les deux clés de phase laisse le classement intact",
    }
    phased = _phased_tools()
    assert len(phased) >= 6, phased
    for tool in phased:
        spec = tools.TOOLS[tool]
        text = spec["input_schema"]["properties"]["phase"]["description"]
        clause = next(v for k, v in by_prefix.items() if tool.startswith(k))
        if tool in own:
            assert own[tool] in spec["description"], tool
            assert not any(c in text for c in clauses), tool
        else:
            assert text.endswith(clause), tool
            assert not any(c in text for c in clauses - {clause}), tool
    for tool in ("create_task", "add_protocol_step"):
        assert tools._PHASE_OMIT_UNCLASSIFIED in (
            tools.TOOLS[tool]["input_schema"]["properties"]["phase"]
            ["description"]), tool
    for bulk_tool in ("create_time_entries_bulk", "create_expenses_bulk"):
        item_p = (tools.TOOLS[bulk_tool]["input_schema"]["properties"]
                  ["entries"]["items"]["properties"]["phase"]["description"])
        assert tools._PHASE_OMIT_UNCLASSIFIED in item_p, bulk_tool
    assert handlers._resolve_phase_pair({}) == ("", "")
    assert "get_current_phase_for_dossier" not in inspect.getsource(handlers)
    bulk = []
    for tool, spec in tools.TOOLS.items():
        entries = spec["input_schema"]["properties"].get("entries", {})
        items = entries.get("items", {}).get("properties", {})
        if "phase" not in items:
            continue
        bulk.append(tool)
        if tool.startswith("set_"):
            assert ("sinon refusée" in entries["description"]), tool
        else:
            assert tool.startswith("create_"), tool
            assert items["phase"]["description"].endswith(
                tools._PHASE_OMIT_UNCLASSIFIED), tool
            assert "sinon refusée" not in entries["description"], tool
    assert len(bulk) >= 4, bulk


def test_phase_prefix_invariant_over_the_exposed_enums():
    from utils import phases as phases_mod

    props = tools.TOOLS["create_task"]["input_schema"]["properties"]
    for sp in props["sous_phase"]["enum"]:
        assert phases_mod.phase_of(sp) in props["phase"]["enum"], sp


def test_schema_rejects_unknown_phase_codes():
    schema = tools.TOOLS["create_task"]["input_schema"]
    assert tools.validate_args(schema, {"title": "x", "phase": "ZZZ"})
    assert tools.validate_args(schema, {"title": "x", "sous_phase": "CTS-77"})
    assert tools.validate_args(schema, {"title": "x", "phase": ""})
    assert not tools.validate_args(schema, {"title": "x", "phase": "CTS"})


def test_resolve_phase_pair_ergonomics():
    assert handlers._resolve_phase_pair({}) == ("", "")
    assert handlers._resolve_phase_pair({"phase": "CTS"}) == ("CTS", "CTS-00")
    assert handlers._resolve_phase_pair({"sous_phase": "CTS-02"}) == ("CTS", "CTS-02")
    with pytest.raises(tools.ToolArgumentError, match="n'appartient pas"):
        handlers._resolve_phase_pair({"phase": "INT", "sous_phase": "CTS-02"})


def test_create_time_entry_stores_and_echoes_phase(monkeypatch):
    from tests._fake_firestore import install
    import mcp.write_support as write_support
    install(monkeypatch, write_support)
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    seen = []

    def _create(rows):
        seen.extend(rows)
        return [{**rows[0], "id": "te-new", "amount": 30000}], []

    monkeypatch.setattr(handlers.time_entry_model, "create_time_entries_bulk", _create)
    payload = handlers.create_time_entries_bulk({
        "entries": [{
            "dossier_id": "d1", "date": "2026-08-10",
            "description": "Rédaction de la défense", "hours": 1.0,
            "sous_phase": "CTS-02",
        }],
        "idempotency_key": "cle-tools-phase-1",
    })
    assert seen[0]["phase"] == "CTS"
    assert seen[0]["sous_phase"] == "CTS-02"
    assert payload["entities"][0]["phase"] == "CTS"
    assert payload["entities"][0]["sous_phase"] == "CTS-02"


def test_create_expense_without_phase_stays_blank(monkeypatch):
    from tests._fake_firestore import install
    import mcp.write_support as write_support
    install(monkeypatch, write_support)
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())
    seen = []

    def _create(rows):
        seen.extend(rows)
        return [{**rows[0], "id": "e-new"}], []

    monkeypatch.setattr(handlers.expense_model, "create_expenses_bulk", _create)
    payload = handlers.create_expenses_bulk({
        "entries": [{
            "dossier_id": "d1", "date": "2026-08-10",
            "description": "Timbre", "amount_cents": 10500,
        }],
        "idempotency_key": "cle-tools-phase-2",
    })
    assert seen[0]["phase"] == "" and seen[0]["sous_phase"] == ""
    assert payload["entities"][0]["phase"] == ""


def test_create_task_contradictory_pair_refused_before_write(monkeypatch, bumps):
    _stub_dossier_reads(monkeypatch,
                        lambda i: _wdossier())

    def _must_not_run(_data):
        raise AssertionError("a contradictory pair reached the model")

    monkeypatch.setattr(handlers.task_model, "create_task", _must_not_run)
    with pytest.raises(tools.ToolArgumentError):
        handlers.create_task({
            "dossier_id": "d1", "title": "x",
            "phase": "INT", "sous_phase": "CTS-02",
        })
    assert bumps["bump"] == []
