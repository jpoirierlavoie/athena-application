"""Prééminence de la catégorie du juriste sur la réanalyse, suivi des divergences et séparation des confirmations."""

import os
import pathlib
import sys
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
    import dav.sync as dav_sync
    import mcp.handlers as handlers
    import mcp.output_schemas as output_schemas
    import mcp.tools as tools
    import mcp.write_support as write_support
    from models import document as document_model
    from models import provenance
    import routes.documents as documents_routes

from tests._fake_firestore import install  # noqa: E402

# Imported under mocked Firestore so the db fixture patches their module-level db.
_ = (dav_sync, write_support)

UTC = timezone.utc
DT = datetime(2026, 3, 4, tzinfo=UTC)
CONFIRMED_AT = datetime(2026, 9, 1, 14, 0, tzinfo=UTC)
PRIVATE_TEXT = "Texte-privé-7QX"
PRIVATE_NAME = "Tremblay-Q9"


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n in ("dav.sync", "mcp.write_support"))
            and getattr(m, "db", None) is not None]


def _doc(fake, did, **over):
    record = {**document_model._default_doc(), "id": did,
              "dossier_id": "d1", "display_name": f"Pièce {did}",
              # Not previewable: the detail page never asks Storage for a URL.
              "filename": "lot.zip", "file_type": "application/zip",
              "category": "autre", "category_source": "juriste",
              "created_at": DT, "updated_at": DT, "etag": f"e-{did}"}
    record.update(over)
    fake.seed(f"documents/{did}", record)


def _confirmed_analysis(sous_nature: str) -> dict:
    champ, errors = document_model._analyse_derivee(
        {"sous_nature": sous_nature}, document={"category": "autre"})
    assert not errors, errors
    champ.update({"confirme": True, "confirme_par": "me@cabinet.ca",
                  "confirme_le": CONFIRMED_AT})
    return champ


@pytest.fixture
def fake(monkeypatch):
    fake = install(monkeypatch, *_fake_modules())
    fake.seed("dossiers/d1", {"id": "d1", "file_number": "2026-001",
                              "title": "Dossier", "status": "actif"})
    _doc(fake, "choisi", category="correspondance", category_set_by_lawyer=True)
    _doc(fake, "concorde", category="procédure", category_set_by_lawyer=True)
    _doc(fake, "ancien", category="jugement")
    # Legacy « autre » protected via confirmed analysis.
    _doc(fake, "confirme_ancien", category="autre",
         analyse=_confirmed_analysis("CAB_MEMO"))
    _doc(fake, "defaut", category="autre", category_set_by_lawyer=False)
    _doc(fake, "presume", category="preuve", category_source="mcp",
         category_set_by_lawyer=False)
    return fake


_SORTIE = {"sous_nature": "PROC_DEM_INTRO", "privileges": ["PUBLIC"],
           "resume": PRIVATE_TEXT, "parties_mentionnees": [PRIVATE_NAME]}


def _record(did, **over):
    return document_model.record_analyse(did, {**_SORTIE, **over})


def _journal(fake, did) -> list[dict]:
    return list(fake.peek_collection(
        f"documents/{did}/{document_model.ANALYSES_SUBCOLLECTION}").values())


def _analyse_tool(did, **over):
    return handlers.record_document_analysis(
        {"document_id": did, **_SORTIE, **over})


# ── The rule, in the model ────────────────────────────────────────────────


def test_the_lawyers_category_is_kept_and_the_gap_recorded(fake):
    doc, errors = _record("choisi")
    assert errors == [], errors
    stored = fake.peek("documents/choisi")
    assert stored["category"] == "correspondance"
    assert stored["category_source"] == "juriste"
    assert stored["category_set_by_lawyer"] is True
    a = stored["analyse"]
    assert a["nature_detectee"] == "procédure"
    assert a["categorie_derivee"] == "procédure"
    assert a["categorie_conservee"] is True
    assert a["divergence_categorie"] is True
    assert a["categorie_precedente"] == "correspondance"
    assert a["categorie_remplacee"] is False
    assert a["remplace_un_choix_du_juriste"] is False
    [entry] = _journal(fake, "choisi")
    assert entry["divergence_categorie"] is True
    assert entry["categorie_derivee"] == "procédure"
    assert doc["category"] == "correspondance"


def test_a_new_run_is_never_confirmed_and_records_the_prior_confirmation(fake):
    """A new analysis run starts unconfirmed and records the prior confirmation without carrying it over."""
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _, errors = _record("qualifie")
    assert errors == [], errors
    stored = fake.peek("documents/qualifie")
    a = stored["analyse"]
    assert (a["confirme"], a["confirme_par"], a["confirme_le"]) == (
        False, None, None)
    assert a["confirmation_precedente"] == {"par": "me@cabinet.ca",
                                            "le": CONFIRMED_AT}
    assert a["sous_nature"] == "PROC_DEM_INTRO"
    assert stored["category"] == "correspondance"
    assert stored["category_source"] == "juriste"
    assert stored["category_set_by_lawyer"] is True
    assert a["categorie_conservee"] is True and a["divergence_categorie"] is True
    assert "category_confirmed_by" not in stored
    assert document_model.category_set_by_lawyer(stored) is True
    [entry] = _journal(fake, "qualifie")
    assert entry["confirme"] is False and entry["confirme_par"] is None
    assert entry["confirmation_precedente"] == a["confirmation_precedente"]


def test_a_run_on_an_unconfirmed_analysis_records_no_prior_confirmation(fake):
    _record("choisi")
    _record("choisi")
    stored = fake.peek("documents/choisi")
    assert stored["analyse"]["confirmation_precedente"] is None
    assert stored["analyse"]["confirme"] is False


def test_a_legacy_autre_whose_analysis_he_confirmed_is_his(fake):
    """Legacy « autre » protected via prior analysis confirmation gets explicit lawyer protection on re-analysis."""
    stored = fake.peek("documents/confirme_ancien")
    assert document_model.category_set_by_lawyer(stored) is True
    _, errors = _record("confirme_ancien")
    assert errors == [], errors
    after = fake.peek("documents/confirme_ancien")
    assert after["category"] == "autre"
    assert after["analyse"]["confirme"] is False
    assert after["analyse"]["divergence_categorie"] is True
    assert after["category_set_by_lawyer"] is True
    assert after["category_source"] == "juriste"
    assert after["category_confirmed_by"] == "me@cabinet.ca"
    assert after["category_confirmed_at"] == CONFIRMED_AT
    assert document_model.category_set_by_lawyer(after) is True
    _, errors = _record("confirme_ancien", sous_nature="JUG_JUGEMENT")
    assert errors == [], errors
    again = fake.peek("documents/confirme_ancien")
    assert again["category"] == "autre"
    assert again["analyse"]["categorie_conservee"] is True
    assert again["analyse"]["confirmation_precedente"] is None
    assert again["category_confirmed_at"] == CONFIRMED_AT
    # Presumed category update still refused.
    with provenance.writing_via("mcp", tool="update_document"):
        doc, errs, changed = document_model.update_metadata(
            "confirme_ancien", {"category": "preuve"}, source="mcp")
    assert doc is None and errs == [document_model.MCP_CATEGORY_ON_LAWYERS]


@pytest.mark.parametrize("record, expected", [
    ({}, {}),
    ({"category": "autre",
      "analyse": {"sous_nature": "CAB_MEMO", "confirme": False}}, {}),
    ({"category": "autre", "category_set_by_lawyer": True,
      "analyse": {"confirme": True, "confirme_par": "a", "confirme_le": DT}},
     {}),
    ({"category": "jugement",
      "analyse": {"confirme": True, "confirme_par": "a", "confirme_le": DT}},
     {}),
    ({"category": "autre",
      "analyse": {"confirme": True, "confirme_par": "a", "confirme_le": DT}},
     {"category_set_by_lawyer": True, "category_source": "juriste",
      "category_confirmed_by": "a", "category_confirmed_at": DT}),
    # Contradictory shape (source « analyse ») written by confirmer_analyse.
    ({"category": "jugement", "category_source": "analyse",
      "analyse": {"confirme": True, "confirme_par": "a", "confirme_le": DT}},
     {"category_set_by_lawyer": True, "category_source": "juriste",
      "category_confirmed_by": "a", "category_confirmed_at": DT}),
    ({"category": "jugement", "category_source": "analyse",
      "category_confirmed_by": "b",
      "analyse": {"confirme": True, "confirme_par": "a", "confirme_le": DT}},
     {"category_set_by_lawyer": True, "category_source": "juriste"}),
])
def test_the_category_protection_made_explicit(record, expected):
    assert document_model._category_protection_from(record) == expected


def test_a_legacy_category_held_to_be_his_is_kept(fake):
    _, errors = _record("ancien")
    assert errors == [], errors
    stored = fake.peek("documents/ancien")
    assert stored["category"] == "jugement"
    assert stored["category_source"] == "juriste"
    assert stored["analyse"]["divergence_categorie"] is True


@pytest.mark.parametrize("did", ["defaut", "presume"])
def test_a_category_nobody_chose_is_still_replaced(fake, did):
    _, errors = _record(did)
    assert errors == [], errors
    stored = fake.peek(f"documents/{did}")
    assert stored["category"] == "procédure"
    assert stored["category_source"] == "analyse"
    a = stored["analyse"]
    assert a["categorie_conservee"] is False
    assert a["divergence_categorie"] is False
    assert a["categorie_remplacee"] is True
    assert a["confirme"] is False
    assert document_model.analysis_category_divergence(stored) == ""


def test_no_gap_when_his_category_agrees_with_the_analysis(fake):
    _, errors = _record("concorde")
    assert errors == [], errors
    stored = fake.peek("documents/concorde")
    assert stored["category"] == "procédure"
    assert stored["category_source"] == "juriste"
    assert stored["analyse"]["categorie_conservee"] is True
    assert stored["analyse"]["divergence_categorie"] is False
    assert document_model.analysis_category_divergence(stored) == ""


@pytest.mark.parametrize("doc, gap", [
    ({}, ""),
    ({"category": "correspondance", "category_set_by_lawyer": True,
      "analyse": {"sous_nature": "PROC_DEM_INTRO",
                  "categorie_derivee": "procédure"}}, "procédure"),
    ({"category": "procédure", "category_set_by_lawyer": True,
      "analyse": {"sous_nature": "PROC_DEM_INTRO",
                  "categorie_derivee": "procédure",
                  "divergence_categorie": True}}, ""),
    ({"category": "jugement", "category_set_by_lawyer": True,
      "analyse": {"sous_nature": "PROC_DEM_INTRO",
                  "categorie_derivee": "procédure",
                  "divergence_categorie": False}}, "procédure"),
    ({"category": "jugement",
      "analyse": {"sous_nature": "PROC_DEM_INTRO",
                  "nature_detectee": "procédure"}}, "procédure"),
    ({"category": "autre", "category_source": "analyse",
      "analyse": {"sous_nature": "PROC_DEM_INTRO",
                  "nature_detectee": "procédure"}}, ""),
])
def test_the_gap_is_read_from_the_current_state(doc, gap):
    assert document_model.analysis_category_divergence(doc) == gap


def test_the_lawyers_choice_landing_before_the_commit_is_kept(fake, monkeypatch):
    """Model checks lawyer category inside its transaction so concurrent web choices win without stale etag."""
    real = document_model.get_document_strict

    def racing(document_id):
        result = real(document_id)
        fake.external_write("documents/defaut", {
            **fake.peek("documents/defaut"), "category": "pièce",
            "category_set_by_lawyer": True})
        return result

    monkeypatch.setattr(document_model, "get_document_strict", racing)
    result = _analyse_tool("defaut")
    stored = fake.peek("documents/defaut")
    assert stored["category"] == "pièce"
    assert stored["category_source"] == "juriste"
    assert result["category"] == "pièce"
    assert any("CONSERVÉE" in w for w in result["warnings"])


# ── The connector says it ─────────────────────────────────────────────────


def test_the_tool_names_the_gap_without_quoting_the_document(fake):
    result = _analyse_tool("choisi")
    assert result["category"] == "correspondance"
    assert result["category_source"] == "juriste"
    echo = result["analyse"]
    assert echo["categorie_derivee"] == "procédure"
    assert echo["categorie_conservee"] is True
    assert echo["divergence_categorie"] is True
    text = " ".join(result["warnings"])
    assert "Catégorie du juriste CONSERVÉE" in text
    assert "« correspondance »" in text and "« procédure »" in text
    assert "dites-le au juriste" in text
    assert "reste la sienne" in text
    assert "Classification PRÉSUMÉE" not in text
    assert "est remplacée" not in text
    # Codes and vocabulary only — never a line of the document.
    assert PRIVATE_TEXT not in text and PRIVATE_NAME not in text
    schema = output_schemas.OUTPUT_SCHEMAS["record_document_analysis"]
    assert tools.validate_args(schema, result) == []


def test_a_kept_legacy_category_reads_juriste_never_blank(fake):
    """Legacy doc without category_source reads « juriste » when preserved by analysis."""
    _doc(fake, "sans_source", category="jugement")
    record = fake.peek("documents/sans_source")
    del record["category_source"]
    fake.seed("documents/sans_source", record)
    result = _analyse_tool("sans_source")
    assert result["category"] == "jugement"
    assert result["category_source"] == "juriste"
    assert "category_source" not in fake.peek("documents/sans_source")


def test_the_tool_says_his_confirmation_covered_the_previous_analysis(fake):
    """Tool warning notes prior confirmation covered the previous run without naming user/time/content."""
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    result = _analyse_tool("qualifie")
    assert result["analyse"]["confirme"] is False
    text = " ".join(result["warnings"])
    assert "votre confirmation couvrait l'analyse précédente, pas celle-ci" in text
    assert "La catégorie, elle, reste la sienne." in text
    assert "« Présumée »" in text
    for gone in ("CONSERVÉES", "confirmée avant cette analyse",
                 "sans qu'il l'ait lue"):
        assert gone not in text, gone
    for private in (PRIVATE_TEXT, PRIVATE_NAME, "me@cabinet.ca", "01/09"):
        assert private not in text, private
    schema = output_schemas.OUTPUT_SCHEMAS["record_document_analysis"]
    assert tools.validate_args(schema, result) == []

def test_list_documents_reports_a_new_run_unconfirmed(fake):
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))

    def row():
        return {r["id"]: r for r in handlers.list_documents(
            {"dossier_id": "d1"})["items"]}["qualifie"]

    assert row()["analyse_confirmee"] is True
    _analyse_tool("qualifie")
    assert row()["analyse_confirmee"] is False
    assert row()["category_presumee"] is False
    _, errors = document_model.confirmer_analyse("qualifie", "me@cabinet.ca")
    assert errors == [], errors
    assert row()["analyse_confirmee"] is True


def test_no_connector_write_confirms_an_analysis_or_a_presumed_category(fake):
    """Every connector write leaves analyses unconfirmed and unchosen categories presumed."""
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _doc(fake, "vierge", category="autre", category_set_by_lawyer=False)
    analysed = ("choisi", "concorde", "ancien", "confirme_ancien", "defaut",
                "presume", "qualifie")
    for did in analysed:
        _analyse_tool(did)
    rows = {r["id"]: r for r in handlers.list_documents(
        {"dossier_id": "d1"})["items"]}
    for did in analysed:
        stored = fake.peek(f"documents/{did}")
        a = stored["analyse"]
        assert (a["confirme"], a["confirme_par"], a["confirme_le"]) == (
            False, None, None), did
        assert all(e["confirme"] is False for e in _journal(fake, did)), did
        assert rows[did]["analyse_confirmee"] is False, did
    for did in ("defaut", "presume"):
        stored = fake.peek(f"documents/{did}")
        assert stored["category_source"] == "analyse", did
        assert document_model.category_set_by_lawyer(stored) is False, did
        assert "category_confirmed_by" not in stored, did
    handlers.update_document({"document_id": "vierge", "category": "preuve"})
    stored = fake.peek("documents/vierge")
    assert stored["category"] == "preuve"
    assert stored["category_source"] == "mcp"
    assert stored["category_set_by_lawyer"] is False
    assert "category_confirmed_by" not in stored
    assert document_model.category_set_by_lawyer(stored) is False

def test_a_replacement_is_never_called_his_choice(fake):
    result = _analyse_tool("defaut")
    assert result["category"] == "procédure"
    text = " ".join(result["warnings"])
    assert "ni comme choisie ni comme confirmée par le juriste" in text
    assert "posée dans l'application" not in text
    assert "Classification PRÉSUMÉE" in text


def test_the_audit_line_carries_the_kept_category_and_the_gap(fake, monkeypatch):
    """Audit line carries category codes only."""
    import utils.logging_setup as ls

    seen = []
    real = ls.log_mcp_event

    def spy(*a, **k):
        seen.append((a, k))
        return real(*a, **k)

    monkeypatch.setattr(ls, "log_mcp_event", spy)
    _analyse_tool("choisi")
    [(args, kwargs)] = [s for s in seen if s[0][0] == "mcp_document_analysed"]
    assert kwargs["categorie_conservee"] is True
    assert kwargs["divergence_categorie"] is True
    assert kwargs["categorie_remplacee"] is False
    assert kwargs["confirmation_precedente"] is False
    seen.clear()
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _analyse_tool("qualifie")
    [(args, kwargs)] = [s for s in seen if s[0][0] == "mcp_document_analysed"]
    assert kwargs["confirmation_precedente"] is True

def test_list_documents_flags_the_gap(fake):
    _record("choisi")
    _record("defaut")
    rows = {r["id"]: r for r in handlers.list_documents(
        {"dossier_id": "d1"})["items"]}
    assert rows["choisi"]["divergence_categorie"] is True
    assert rows["choisi"]["nature_detectee"] == "procédure"
    assert rows["choisi"]["category"] == "correspondance"
    assert rows["defaut"]["divergence_categorie"] is False
    assert rows["presume"]["divergence_categorie"] is False


# ── update_document: the lawyer's rule is judged FIRST ───────────────────


def _qualified_and_confirmed(fake, did):
    """An analysed document with lawyer-confirmed category and analysis."""
    _doc(fake, did, category="correspondance", category_source="analyse",
         analyse=document_model._analyse_derivee(
             {"sous_nature": "CORR_TIERS"}, document={"category": "autre"})[0])
    doc, errors = document_model.confirmer_analyse(did, "me@cabinet.ca")
    assert not errors, errors

def test_on_his_analysed_document_the_refusal_says_tell_him(fake):
    _qualified_and_confirmed(fake, "qualifie")
    before = fake.peek("documents/qualifie")
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        handlers.update_document({"document_id": "qualifie",
                                  "category": "preuve"})
    text = str(excinfo.value)
    assert "dites-le au juriste" in text
    assert "Une analyse la garderait aussi" in text
    assert "enregistrez une nouvelle analyse" not in text
    assert fake.peek("documents/qualifie") == before

def test_the_model_judges_his_rule_before_the_analysis_rule(fake):
    _qualified_and_confirmed(fake, "qualifie")
    with provenance.writing_via("mcp", tool="update_document"):
        doc, errors, changed = document_model.update_metadata(
            "qualifie", {"category": "preuve"}, source="mcp")
    assert doc is None and changed is False
    assert errors == [document_model.MCP_CATEGORY_ON_LAWYERS]


def test_an_analysed_document_that_is_not_his_still_points_to_the_analysis(fake):
    _record("defaut")
    with pytest.raises(tools.ToolArgumentError) as excinfo:
        handlers.update_document({"document_id": "defaut",
                                  "category": "preuve"})
    assert "enregistrez une nouvelle analyse" in str(excinfo.value)


# ── update_analyse: an edit of another field keeps his category ─────────


def test_editing_another_field_keeps_the_category_an_analysis_kept(fake):
    """Lawyer analysis edits re-derive category only when sub-nature changes."""
    _record("choisi")
    doc, errors = document_model.update_analyse(
        "choisi", {"auteur": "Un Toit en Réserve"}, par="me@cabinet.ca")
    assert errors == [], errors
    stored = fake.peek("documents/choisi")
    assert stored["category"] == "correspondance"
    a = stored["analyse"]
    assert a["confirme"] is True
    assert a["categorie_conservee"] is True
    assert a["divergence_categorie"] is True
    assert document_model.analysis_category_divergence(stored) == "procédure"

def test_the_lawyers_edit_records_the_confirmation_it_replaces(fake):
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _, errors = document_model.update_analyse(
        "qualifie", {"auteur": "Un Toit en Réserve"}, par="autre@cabinet.ca")
    assert errors == [], errors
    a = fake.peek("documents/qualifie")["analyse"]
    assert a["confirme"] is True and a["confirme_par"] == "autre@cabinet.ca"
    assert a["confirmation_precedente"] == {"par": "me@cabinet.ca",
                                            "le": CONFIRMED_AT}

def test_requalifying_rederives_the_category(fake):
    _record("choisi")
    _, errors = document_model.update_analyse(
        "choisi", {"sous_nature": "JUG_JUGEMENT"}, par="me@cabinet.ca")
    assert errors == [], errors
    stored = fake.peek("documents/choisi")
    assert stored["category"] == "jugement"
    assert stored["analyse"]["categorie_conservee"] is False
    assert stored["analyse"]["divergence_categorie"] is False
    assert stored["analyse"]["categorie_remplacee"] is True


# ── The document page shows it ────────────────────────────────────────────


@pytest.fixture
def client(fake):
    from flask import Flask

    from tz import to_mtl
    from utils.icons import ms

    with mock.patch("google.cloud.firestore.Client"):
        import routes.dossiers as dossiers_routes
        import routes.parties as parties_routes
        import routes.notes as notes_routes
        import routes.tasks as tasks_routes
        import routes.hearings as hearings_routes
        import routes.invoices as invoices_routes
        import routes.protocols as protocols_routes
        import routes.time_expenses as time_expenses_routes
        import routes.doc_templates as doc_templates_routes

    app = Flask(__name__, template_folder=str(_ATHENA / "templates"),
                static_folder=str(_ATHENA / "static"))
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms,
                                 csp_nonce="n")
    app.jinja_env.filters.update(to_mtl=to_mtl, jsattr=lambda v: v,
                                 phone=lambda v: v,
                                 cents_fr=str,
                                 markdown=lambda v: v)
    for bp in (parties_routes.parties_bp, dossiers_routes.dossiers_bp,
               time_expenses_routes.time_expenses_bp,
               documents_routes.documents_bp, notes_routes.notes_bp,
               tasks_routes.tasks_bp, protocols_routes.protocols_bp,
               hearings_routes.hearings_bp,
               doc_templates_routes.doc_templates_bp,
               invoices_routes.invoices_bp):
        app.register_blueprint(bp)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = "u1"
        s["email"] = "test@example.com"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return c


_NOTE = "L'analyse suggère la catégorie « Procédure » ; la vôtre est conservée."


def _flat(html: str) -> str:
    return " ".join(html.split())

def test_the_detail_page_shows_the_gap(client, fake):
    _record("choisi")
    _record("choisi")
    html = _flat(client.get("/documents/choisi").get_data(as_text=True))
    assert _NOTE in html
    assert "suggérait « procédure » (votre catégorie conservée)" in html


def test_the_gap_stays_visible_once_the_analysis_is_confirmed(client, fake):
    """Category divergence note sits outside the unconfirmed-analysis block."""
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _record("qualifie")
    html = _flat(client.get("/documents/qualifie").get_data(as_text=True))
    assert "Présumée" in html
    assert _NOTE in html
    _, errors = document_model.confirmer_analyse("qualifie", "me@cabinet.ca")
    assert errors == [], errors
    html = _flat(client.get("/documents/qualifie").get_data(as_text=True))
    assert "Confirmée" in html and "Présumée" not in html
    assert _NOTE in html


# ── Confirmation does not carry over to next run ────────────────────────


def _confirmed_then_reanalysed_with_an_alert(fake):
    """Confirmed document re-analysed with a judgment alert."""
    _doc(fake, "qualifie", category="correspondance",
         category_set_by_lawyer=True, analyse=_confirmed_analysis("CORR_TIERS"))
    _, errors = _record("qualifie", sous_nature="PV_AUDIENCE_JUGEMENT")
    assert errors == [], errors
    stored = fake.peek("documents/qualifie")
    assert stored["analyse"]["confirme"] is False
    assert stored["analyse"]["alerte_dispositif_detecte"] is True
    return stored


_DISPOSITIF = "Paraît porter le jugement lui-même"


def test_a_reanalysis_of_his_confirmed_document_reads_presumed(client, fake):
    """Re-analysis of a confirmed document renders « Présumée » with alerts visible and footer noting prior confirmation."""
    stored = _confirmed_then_reanalysed_with_an_alert(fake)
    html = _flat(client.get("/documents/qualifie").get_data(as_text=True))
    assert "Présumée" in html
    assert _DISPOSITIF in html
    assert "/documents/qualifie/analyse/confirmer" in html
    assert "Présumée partout tant que non confirmée." in html
    assert "Analyse précédente confirmée le 01/09/2026" in html
    for gone in ("Confirmée avant cette analyse",
                 "Votre confirmation précède cette analyse",
                 "avant cette analyse du"):
        assert gone not in html, gone
    assert stored["analyse"]["confirmation_precedente"] == {
        "par": "me@cabinet.ca", "le": CONFIRMED_AT}

def test_confirming_the_new_run_folds_its_alerts_again(client, fake):
    _confirmed_then_reanalysed_with_an_alert(fake)
    _, errors = document_model.confirmer_analyse("qualifie", "me@cabinet.ca")
    assert errors == [], errors
    html = _flat(client.get("/documents/qualifie").get_data(as_text=True))
    assert "Présumée" not in html
    assert _DISPOSITIF not in html
    assert "Confirmée" in html
    assert "Analyse précédente confirmée" not in html

def test_the_edit_form_says_a_reanalysis_is_presumed(client, fake):
    _confirmed_then_reanalysed_with_an_alert(fake)
    html = _flat(client.get("/documents/qualifie/edit").get_data(as_text=True))
    assert "(PV_AUDIENCE_JUGEMENT) — présumé" in html
    assert "confirmée avant cette analyse" not in html


def test_the_texts_say_a_new_analysis_is_always_presumed():
    """Consent screen and instructions state every new analysis is presumed while lawyer category is preserved."""
    from mcp import disclosure

    families = {f.key: f for f in disclosure.FAMILIES}
    # Consent line states every analysis is presumed; tool description covers prior confirmation.
    line = families["analyse"].consent_fr
    assert "à titre <strong>présumé</strong> jusqu'à votre confirmation" in line
    assert "confirmée avant cette analyse" not in line
    assert "avec votre confirmation" not in line
    assert "jamais sur celle de l'avocat" in families["analyse"].instructions_en
    from mcp import tools as _tools
    assert "remplace toute catégorie présumée/défaut" in (
        _tools.TOOLS["record_document_analysis"]["description"])
    update_doc = _tools.TOOLS["update_document"]["description"]
    assert "sur tout document déjà analysé" in update_doc
    assert "qu'une analyse conserve aussi" in update_doc

def test_the_anterior_confirmation_special_case_is_gone():
    assert not hasattr(document_model, "analysis_confirmation_predates_run")
    for rel in ("routes/documents.py", "templates/documents/_analyse.html",
                "templates/documents/edit.html"):
        text = (_ATHENA / rel).read_text(encoding="utf-8")
        assert "confirmation_anterieure" not in text, rel
        assert "analysis_confirmation_predates_run" not in text, rel


@pytest.mark.parametrize("did", ["defaut", "concorde"])
def test_no_note_without_a_gap(client, fake, did):
    _record(did)
    html = _flat(client.get(f"/documents/{did}").get_data(as_text=True))
    assert "la vôtre est conservée" not in html


def test_the_note_uses_only_compiled_classes():
    """Rendered classes exist in compiled CSS."""
    import re

    css_files = sorted((_ATHENA / "static" / "vendor").glob("app.*.css"))
    assert css_files, "compiled Tailwind artifact not found"
    css = css_files[-1].read_text(encoding="utf-8")
    block = (_ATHENA / "templates" / "documents" / "_analyse.html").read_text(
        encoding="utf-8")
    start = block.index("{% if categorie_suggeree %}")
    note = block[start:block.index("{% endif %}", start)]
    [classes] = re.findall(r'class="([^"]+)"', note)
    for cls in classes.split():
        assert "." + cls.replace(":", "\\:") in css, cls
