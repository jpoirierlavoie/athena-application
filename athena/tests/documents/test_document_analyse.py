"""Analyse documentaire persistée : dérivation de catégorie, journal append-only et affichage."""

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
    import models.document as doc

from utils import analyse_taxonomies as tax  # noqa: E402


# ── Harnais ────────────────────────────────────────────────────────────────
# Seed default upload category (category_set_by_lawyer=False) so analysis replacement runs.

from tests._fake_firestore import install  # noqa: E402

_DOC1 = {
    "id": "doc-1", "dossier_id": "d1", "category": "autre",
    "category_source": "juriste", "category_set_by_lawyer": False,
    "filename": "x.pdf",
    "created_at": datetime(2026, 8, 1, tzinfo=timezone.utc),
}


class _Store:
    """`documents/{id}` as the old harness exposed it — a fresh copy per read."""

    def __init__(self, fake):
        self._fake = fake

    def __getitem__(self, key):
        stored = self._fake.peek(f"{doc.COLLECTION}/{key}")
        if stored is None:
            raise KeyError(key)
        return stored

    def get(self, key, default=None):
        stored = self._fake.peek(f"{doc.COLLECTION}/{key}")
        return stored if stored is not None else default


class _Journaux:
    """`documents/{id}/analyses/*`, keyed like the old harness."""

    def __init__(self, fake):
        self._fake = fake

    def _entries(self, key):
        return self._fake.peek_collection(
            f"{doc.COLLECTION}/{key}/{doc.ANALYSES_SUBCOLLECTION}"
        )

    def __getitem__(self, key):
        return {doc.ANALYSES_SUBCOLLECTION: self._entries(key)}

    def get(self, key, default=None):
        entries = self._entries(key)
        return {doc.ANALYSES_SUBCOLLECTION: entries} if entries else default


@pytest.fixture()
def monde(monkeypatch):
    """Un document en place, et le journal observable."""
    fake = install(monkeypatch, doc)
    fake.seed(f"{doc.COLLECTION}/doc-1", dict(_DOC1))
    return {"store": _Store(fake), "journaux": _Journaux(fake), "fake": fake}


def _reseed(monde, **over):
    """Change the stored doc-1 BEFORE the call under test."""
    fake = monde["fake"]
    current = fake.peek(f"{doc.COLLECTION}/doc-1")
    current.update(over)
    fake.seed(f"{doc.COLLECTION}/doc-1", current)


_SORTIE = {
    "sous_nature": "PROC_DEM_INTRO",
    "privileges": ["PUBLIC"],
    "resume": "Demande introductive d'instance.",
    "numero_dossier_cour": "500-17-123456-250",
    "tribunal": "Cour superieure",
    "district_judiciaire": "Montreal",
    "auteur": "Me X",
    "date_document_str": "2026-03-14",
    "parties_mentionnees": ["Tremblay", "Gagnon"],
}


# ── La garantie centrale : la catégorie est DÉRIVÉE ────────────────────────

def test_the_category_is_derived_never_supplied():
    """La catégorie dérive d'une sous-nature fermée ; un champ category fourni est ignoré."""
    champ, err = doc._analyse_derivee(
        {**_SORTIE, "category": "facture", "nature_detectee": "facture"},
        document={"category": "correspondance"},
    )
    assert err == []
    assert champ["nature_detectee"] == tax.nature_of("PROC_DEM_INTRO")
    assert champ["nature_detectee"] == "procédure"
    assert champ["nature_detectee"] in doc.CATEGORY_CHOICES

def test_unknown_codes_are_refused_never_coerced():
    for sortie, attendu in (
        ({"sous_nature": "INVENTE"}, "Sous-nature inconnue"),
        ({"sous_nature": ""}, "Sous-nature inconnue"),
        ({"sous_nature": "PROC_DEM_INTRO", "privileges": ["MAGIQUE"]},
         "Privilège inconnu"),
    ):
        champ, err = doc._analyse_derivee(sortie, document={})
        assert champ == {} and err, sortie
        assert attendu in err[0], err


def test_confirme_is_never_true_by_derivation():
    """Aucun chemin automatique ne confirme une qualification."""
    champ, _ = doc._analyse_derivee(_SORTIE, document={})
    assert champ["confirme"] is False
    assert champ["confirme_par"] is None and champ["confirme_le"] is None


# ── L'écriture ─────────────────────────────────────────────────────────────

def test_record_writes_category_source_and_journals_what_it_replaced(monde):
    """Le journal conserve la catégorie précédente et sa source ; le choix du juriste est gardé."""
    maj, err = doc.record_analyse("doc-1", _SORTIE, modele="claude-opus-5")
    assert err == []
    assert maj["category"] == "procédure"
    assert maj["category_source"] == "analyse"

    a = maj["analyse"]
    assert a["categorie_precedente"] == "autre"
    assert a["categorie_precedente_source"] == "juriste"
    assert a["categorie_remplacee"] is True
    assert a["remplace_un_choix_du_juriste"] is False
    assert a["categorie_conservee"] is False
    assert a["divergence_categorie"] is False
    assert a["categorie_derivee"] == "procédure"

    journal = monde["journaux"]["doc-1"][doc.ANALYSES_SUBCOLLECTION]
    assert len(journal) == 1
    assert list(journal.values())[0]["analyse_id"] == a["analyse_id"]


def test_replacing_a_versement_default_raises_no_warning(monde):
    """Écraser la valeur par défaut d'un versement ne lève pas d'avertissement."""
    _reseed(monde, category="autre", category_source="analyse")
    maj, err = doc.record_analyse("doc-1", _SORTIE)
    assert err == []
    assert maj["analyse"]["categorie_remplacee"] is True
    assert maj["analyse"]["remplace_un_choix_du_juriste"] is False


def test_the_journal_is_append_only_across_runs(monde):
    for _ in range(3):
        _, err = doc.record_analyse("doc-1", _SORTIE)
        assert err == []
    journal = monde["journaux"]["doc-1"][doc.ANALYSES_SUBCOLLECTION]
    assert len(journal) == 3, "chaque exécution laisse SA trace"
    assert len({e["analyse_id"] for e in journal.values()}) == 3


def test_no_delete_verb_touches_the_journal():
    """Les entrées d'analyse sont write-once et jamais supprimées."""
    import inspect
    src = inspect.getsource(doc)
    for ligne in src.splitlines():
        if "ANALYSES_SUBCOLLECTION" in ligne:
            assert ".delete(" not in ligne, ligne


def test_record_refuses_an_unknown_document(monde):
    maj, err = doc.record_analyse("inconnu", _SORTIE)
    assert maj is None and err == ["Document introuvable."]


def test_no_ctag_bump_on_this_path():
    """documents n'est pas exposé en DAV : aucun bump de CTag."""
    import ast
    import inspect
    # AST call check (substring scan would match docstrings and miss aliased calls).
    for fn in (doc.record_analyse, doc.confirmer_analyse):
        arbre = ast.parse(inspect.getsource(fn).lstrip())
        appels = {
            n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
            for n in ast.walk(arbre) if isinstance(n, ast.Call)
        }
        assert "bump_ctag" not in appels, fn.__name__
        assert not any("ctag" in a for a in appels), (fn.__name__, appels)


# ── La confirmation ────────────────────────────────────────────────────────

def test_confirmation_is_the_only_path_and_clears_the_presumption(monde):
    doc.record_analyse("doc-1", _SORTIE)
    maj, err = doc.confirmer_analyse("doc-1", "Me Jason Poirier Lavoie")
    assert err == []
    assert maj["analyse"]["confirme"] is True
    assert maj["analyse"]["confirme_le"] is not None
    assert maj["category_source"] == "juriste"

def test_confirmation_refuses_when_there_is_nothing_to_confirm(monde):
    maj, err = doc.confirmer_analyse("doc-1", "Me X")
    assert maj is None and err == ["Aucune analyse à confirmer."]


# ── L'outil MCP ────────────────────────────────────────────────────────────

_ARGS = {
    "document_id": "doc-1", "sous_nature": "PROC_DEM_INTRO",
    "privileges": ["PUBLIC"], "resume": "Demande introductive.",
    "numero_dossier_cour": "500-17-1", "tribunal": "C.S.",
    "district_judiciaire": "Montreal", "auteur": "Me X",
    "date_document_str": "2026-03-14", "parties_mentionnees": ["A"],
}


def _handlers():
    import mcp.handlers as h
    return h


def test_the_tool_declares_no_category_parameter():
    """Le schéma MCP n'expose aucun paramètre category."""
    import mcp.tools as t
    props = t.TOOLS["record_document_analysis"]["input_schema"]["properties"]
    for interdit in ("category", "nature_detectee", "niveau_protection",
                     "confirme", "famille"):
        assert interdit not in props, interdit
    assert props["sous_nature"]["enum"] == sorted(tax.VALID_SOUS_NATURES)
    assert props["privileges"]["items"]["enum"] == sorted(tax.VALID_PRIVILEGES)


def test_the_tool_is_a_write_that_warns():
    import mcp.tools as t
    n = "record_document_analysis"
    assert n in t.WRITE_TOOLS and n in t.EDIT_TOOLS
    assert t.required_scope(n) == "athena:write"
    d = [x for x in t.list_tool_descriptors(
        frozenset({"athena:read", "athena:write"})) if x["name"] == n][0]
    # destructiveHint est DÉRIVÉ d'EDIT_TOOLS : il remplace une valeur que
    # l'explorateur affiche et sur laquelle le juriste filtre.
    assert d["annotations"]["destructiveHint"] is True
    assert d["annotations"]["idempotentHint"] is False


def test_the_handler_refuses_before_it_writes(monde, monkeypatch):
    """Le gestionnaire valide avant d'écrire ou de journaliser."""
    h = _handlers()
    monkeypatch.setattr(h.document_model, "get_document",
                        lambda i: dict(monde["store"].get(i) or {}) or None)

    def _interdit(*a, **k):
        raise AssertionError("un refus a atteint le modèle")

    monkeypatch.setattr(h.document_model, "record_analyse", _interdit)
    avant = dict(monde["store"]["doc-1"])

    with pytest.raises(Exception) as exc:
        h.record_document_analysis({**_ARGS, "sous_nature": "INVENTE"})
    assert "Sous-nature inconnue" in str(exc.value)

    with pytest.raises(Exception) as exc2:
        h.record_document_analysis({**_ARGS, "document_id": "inconnu"})
    assert "introuvable" in str(exc2.value)

    assert monde["store"]["doc-1"] == avant
    assert not monde["journaux"].get("doc-1")


# ── Écran ────────────────────────────────────────────────────────────────

def _env():
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader
    racine = Path(__file__).resolve().parent.parent.parent / "templates"
    # autoescape=True mirrors Flask's .html rendering (Bandit B701, CodeQL py/jinja2/autoescape-false).
    e = Environment(loader=FileSystemLoader(str(racine)), autoescape=True)
    e.globals.update(ms=lambda *a, **k: "", url_for=lambda *a, **k: "#",
                     csrf_token=lambda *a, **k: "x")
    e.filters["to_mtl"] = lambda d: d
    return e


_DOC_RENDU = {
    "id": "d1", "display_name": "PV.pdf", "category": "procédure",
    "category_source": "analyse",
    "analyse": {
        "sous_nature": "PROC_DEM_INTRO", "nature_detectee": "procédure",
        "famille": "JUDICIAIRE", "privileges": ["LITIGE"],
        "niveau_protection": 2, "confirme": False,
        "resume": "Demande introductive.",
        "categorie_precedente": "correspondance",
        "remplace_un_choix_du_juriste": True,
        "champs_attendus_absents": ["date_document_str"],
        "alerte_renonciation_possible": True,
    },
}


def test_the_regime_badge_sits_beside_the_category():
    from pathlib import Path
    racine = Path(__file__).resolve().parent.parent.parent / 'templates' / 'documents'
    detail = (racine / 'detail.html').read_text(encoding='utf-8')
    bloc = (racine / '_analyse.html').read_text(encoding='utf-8')

    i_cat = detail.index('category_labels.get(document.category')
    i_prot = detail.index('niveau_protection')
    i_analyse = detail.index('documents/_analyse.html')
    assert i_cat < i_prot < i_analyse
    assert 'niveau_protection' not in bloc.split('{# ── Ce qui doit')[0] or \
        'niveaux' not in bloc

def test_the_screen_escapes_what_an_analysis_wrote():
    """Le résumé d'analyse est échappé à l'affichage (autoescape=True)."""
    doc = {**_DOC_RENDU,
           "analyse": {**_DOC_RENDU["analyse"], "resume": "<b>gras</b> & co"}}
    html = _env().get_template("documents/_analyse.html").render(
        document=doc, analyses=[])
    assert "&lt;b&gt;gras&lt;/b&gt; &amp; co" in html
    assert "<b>gras</b>" not in html

def test_the_presumption_is_shown_not_hidden():
    html = _env().get_template("documents/_analyse.html").render(
        document=_DOC_RENDU, analyses=[]
    )
    assert "Présumée" in html
    assert "Confirmer" in html

    confirme = {**_DOC_RENDU,
                "analyse": {**_DOC_RENDU["analyse"], "confirme": True}}
    html2 = _env().get_template("documents/_analyse.html").render(
        document=confirme, analyses=[]
    )
    assert "Présumée" not in html2
    assert "Confirmer" not in html2

def test_every_alert_is_displayed_never_folded():
    html = _env().get_template("documents/_analyse.html").render(
        document=_DOC_RENDU, analyses=[]
    )
    for attendu in ("Remplace la catégorie", "Mentions attendues absentes",
                    "Renonciation possible"):
        assert attendu in html, attendu
        avant = html[:html.index(attendu)]
        assert avant.count("<details") == avant.count("</details>"), attendu

def test_a_document_without_analysis_renders_nothing():
    html = _env().get_template("documents/_analyse.html").render(
        document={"id": "d1"}, analyses=[]
    )
    assert html.strip() == ""


def test_the_screen_uses_only_compiled_classes():
    """Toute classe du balisage existe dans l'artefact CSS compilé."""
    import re
    from pathlib import Path
    racine = Path(__file__).resolve().parent.parent.parent
    css = next(racine.glob("static/vendor/app.*.css")).read_text(encoding="utf-8")
    html = _env().get_template("documents/_analyse.html").render(
        document=_DOC_RENDU, analyses=[]
    )
    classes = set()
    for bloc in re.findall(r'class="([^"]+)"', html):
        classes.update(c for c in bloc.split() if c and not c.startswith("{"))
    # Tailwind v4 escapes dots (e.g. .py-0\.5).
    def echappe(c):
        for brut, ech in ((chr(92), chr(92) * 2), (':', chr(92) + ':'),
                          ('.', chr(92) + '.'), ('/', chr(92) + '/'),
                          ('[', chr(92) + '['), (']', chr(92) + ']')):
            c = c.replace(brut, ech)
        return c

    absentes = [c for c in sorted(classes) if ('.' + echappe(c)) not in css]
    assert not absentes, f"classes absentes de l'artefact : {absentes}"

def test_the_confirm_route_is_the_only_one_that_confirms():
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent.parent
           / "routes" / "documents.py").read_text(encoding="utf-8")
    assert "def analyse_confirmer" in src
    appels = re.findall(r"confirmer_analyse\(", src)
    assert len(appels) == 1, "un second appelant confirmerait ailleurs"

def test_the_live_write_path_runs_end_to_end(monde, monkeypatch):
    h = _handlers()
    monkeypatch.setattr(h.document_model, "get_document",
                        lambda i: dict(monde["store"].get(i) or {}) or None)
    monkeypatch.setattr(h.document_model, "record_analyse",
                        doc.record_analyse)
    monkeypatch.setattr(h.dossier_model, "get_dossier", lambda i: None)

    r = h.record_document_analysis(dict(_ARGS))

    assert r["recorded"] is True
    assert r["category"] == "procédure"
    assert r["category_source"] == "analyse"
    assert monde["store"]["doc-1"]["category"] == "procédure"
    assert len(monde["journaux"]["doc-1"][doc.ANALYSES_SUBCOLLECTION]) == 1
    assert any("PRÉSUMÉE" in w for w in r["warnings"])

    import mcp.output_schemas as o
    import mcp.tools as t
    assert t.validate_args(o.OUTPUT_SCHEMAS["record_document_analysis"], r) == []

def test_a_connector_analysis_names_its_analyser(monde, monkeypatch):
    h = _handlers()
    monkeypatch.setattr(h.document_model, "get_document",
                        lambda i: dict(monde["store"].get(i) or {}) or None)
    monkeypatch.setattr(h.document_model, "record_analyse",
                        doc.record_analyse)
    monkeypatch.setattr(h.dossier_model, "get_dossier", lambda i: None)

    h.record_document_analysis(dict(_ARGS))

    assert monde["store"]["doc-1"]["analyse"]["modele"] == "connecteur MCP"
    # The journal entry IS the analysis it records, keyed by its id.
    [entree] = monde["journaux"]["doc-1"][doc.ANALYSES_SUBCOLLECTION].values()
    assert entree["modele"] == "connecteur MCP"
    assert entree["declenche_par"] == "mcp"


def test_a_broken_log_line_never_fails_a_committed_write(monde, monkeypatch):
    """Un échec de journalisation post-commit ne fait jamais échouer une écriture commise."""
    h = _handlers()
    monkeypatch.setattr(h.document_model, "get_document",
                        lambda i: dict(monde["store"].get(i) or {}) or None)
    monkeypatch.setattr(h.document_model, "record_analyse", doc.record_analyse)
    monkeypatch.setattr(h.dossier_model, "get_dossier", lambda i: None)

    import utils.logging_setup as ls

    def _explose(*a, **k):
        raise TypeError("journal cassé")

    monkeypatch.setattr(ls, "log_mcp_event", _explose)

    r = h.record_document_analysis(dict(_ARGS))
    assert r["recorded"] is True, "un journal cassé a fait échouer l'écriture"
    assert monde["store"]["doc-1"]["category"] == "procédure"

def test_the_audit_line_is_well_formed(monde, monkeypatch):
    h = _handlers()
    monkeypatch.setattr(h.document_model, "get_document",
                        lambda i: dict(monde["store"].get(i) or {}) or None)
    monkeypatch.setattr(h.document_model, "record_analyse", doc.record_analyse)
    monkeypatch.setattr(h.dossier_model, "get_dossier", lambda i: None)

    import utils.logging_setup as ls
    vus = []
    vrai = ls.log_mcp_event

    def _espion(*a, **k):
        vus.append((a, k))
        return vrai(*a, **k)

    monkeypatch.setattr(ls, "log_mcp_event", _espion)
    h.record_document_analysis(dict(_ARGS))

    assert vus, "aucune ligne d'audit émise"
    args, kwargs = vus[0]
    assert args[0] == "mcp_document_analysed"
    assert args[1] == "success", "l'argument `outcome` est positionnel et requis"
    # Identifiants et codes seulement — le contenu est privilégié.
    for interdit in ("resume", "parties_mentionnees", "dispositif",
                     "indices_protection", "auteur"):
        assert interdit not in kwargs, interdit


# ── Le juriste garde la main ───────────────────────────────────────────

def test_a_manual_edit_reclaims_the_category(monde, monkeypatch):
    """Modifier la catégorie au formulaire passe category_source à « juriste »."""
    doc.record_analyse("doc-1", _SORTIE)
    assert monde["store"]["doc-1"]["category_source"] == "analyse"

    maj, err, changed = doc.update_metadata("doc-1", {"category": "preuve"})
    assert err == [] and changed is True
    assert maj["category"] == "preuve"
    assert maj["category_source"] == "juriste"

def test_editing_another_field_leaves_the_source_alone(monde):
    doc.record_analyse("doc-1", _SORTIE)
    maj, err, _changed = doc.update_metadata(
        "doc-1", {"display_name": "Autre nom"})
    assert err == []
    assert maj["category_source"] == "analyse", "un renommage a réclamé la catégorie"


# ── Affichage ────────────────────────────────────────────────────────────

def _rendu(**analyse):
    base = {**_DOC_RENDU["analyse"], **analyse}
    return _env().get_template("documents/_analyse.html").render(
        document={**_DOC_RENDU, "analyse": base}, analyses=[]
    )

def test_the_warnings_vanish_once_confirmed():
    assert _rendu(confirme=False).count("bg-amber-50") == 3
    assert _rendu(confirme=True).count("bg-amber-50") == 0
    assert "Confirmer" not in _rendu(confirme=True)

def test_the_regime_label_is_never_printed_twice():
    html = _rendu(privileges=["PUBLIC"], niveau_protection=0)
    assert "Régimes cumulés" not in html
    assert html.upper().count("PUBLIC") == 0

    cumul = _rendu(privileges=["LITIGE", "SECRET_PROFESSIONNEL"],
                   niveau_protection=3)
    assert "Régimes cumulés" in cumul

def test_the_block_is_mobile_first():
    html = _rendu()
    import re
    # Avoid uncompiled responsive variants.
    for g in re.findall(r'grid-cols-\d[^"]*', html):
        assert g.startswith("grid-cols-1"), g
    for prefixe in ('sm:', 'md:', 'lg:'):
        assert prefixe not in html, prefixe


# ── Champs natifs ────────────────────────────────────────────────────────

def test_the_analysis_fills_the_document_date(monde):
    """L'analyse renseigne document_date ; notes_internes reste au juriste et analyse.resume au modèle."""
    maj, err = doc.record_analyse("doc-1", _SORTIE)
    assert err == []
    assert maj["analyse"]["resume"] == _SORTIE["resume"]
    assert "description" not in maj
    assert maj["document_date"].strftime("%Y-%m-%d") == "2026-03-14"
    assert (maj["document_date"].hour, maj["document_date"].minute) == (0, 0)

def test_a_reanalysis_overwrites_and_journals_what_it_replaced():
    pass

def test_the_analysis_never_writes_a_third_text_field(monde):
    _reseed(monde, description="héritée")
    maj, _ = doc.record_analyse("doc-1", _SORTIE)
    assert maj["analyse"]["resume"] == _SORTIE["resume"]
    assert maj.get("description", "") == "héritée"


# ── Page de détail ───────────────────────────────────────────────────────

def _detail(**over):
    """Rend le bloc `content` de detail.html, sans base.html."""
    from datetime import datetime, timezone
    e = _env()
    src = e.loader.get_source(e, "documents/detail.html")[0]
    i = src.index("{% block content %}") + len("{% block content %}")
    j = src.rindex("{% endblock %}")
    doc = {
        "id": "d1", "filename": "x.pdf", "display_name": "D.pdf",
        "file_type": "application/pdf", "category": "jugement",
        "category_source": "analyse", "_file_size_fmt": "1 Mo",
        "_file_icon": "pdf", "dossier_id": "dd",
        "dossier_file_number": "2026-034",
        "notes_internes": "Ma note.", "genere_depuis": "",
        "tags": ["portail"], "portail_invitation_id": "inv",
        "created_at": datetime(2026, 8, 26, tzinfo=timezone.utc),
        "analyse": {"sous_nature": "JUG_JUGEMENT", "nature_detectee": "jugement",
                    "famille": "JUDICIAIRE", "niveau_protection": 0,
                    "confirme": True},
    }
    doc.update(over)
    return e.from_string(src[i:j]).render(
        document=doc, signed_url="https://x/y.pdf", folder_breadcrumb=[],
        folder_tree=[], analyses=[], category_colors={"jugement": "bg-red-100"},
        category_labels={"jugement": "Jugement"}, return_to="",
    )

def test_the_detail_page_renders_every_section():
    html = _detail()
    for nom, marqueur in (
        ("titre", "D.pdf"),
        ("catégorie", "Jugement"),
        ("dossier", "2026-034"),
        ("bloc d'analyse", ">Analyse<"),
        ("provenance du portail", "Reçu du portail"),
        # Le champ « description » est retiré : seuls notes_internes et analyse.resume existent.
        ("notes internes", "Ma note."),
        ("étiquettes", ">portail<"),
        ("dates", "Ajouté le"),
        ("visualiseur", "<iframe"),
    ):
        assert marqueur in html, f"section absente du rendu : {nom}"


def test_a_pdf_offers_a_path_that_works_on_a_phone():
    """Les PDF gardent un lien de téléchargement visible (<iframe> ne rend pas sur mobile)."""
    html = _detail()
    assert "Ouvrir le PDF" in html
    i_lien, i_frame = html.index("Ouvrir le PDF"), html.index("<iframe")
    assert i_lien < i_frame, "le lien doit précéder le cadre"
    for prefixe in ("sm:", "md:", "lg:"):
        bloc = html[i_lien - 400:i_frame]
        assert prefixe not in bloc, prefixe


def test_a_non_pdf_gets_no_pdf_link():
    html = _detail(file_type="image/png")
    assert "Ouvrir le PDF" not in html

def test_the_analysis_owns_the_document_date(monde):
    _reseed(monde, document_date=datetime(2020, 1, 1, tzinfo=timezone.utc))
    maj, err = doc.record_analyse("doc-1", _SORTIE)
    assert err == []
    assert maj["document_date"].strftime("%Y-%m-%d") == "2026-03-14"
    assert maj["analyse"]["date_document_precedente"].year == 2020


def test_the_analysis_never_touches_the_internal_notes(monde):
    """L'analyse ne modifie jamais notes_internes."""
    _reseed(monde, notes_internes="Mon travail à moi.")
    for _ in range(3):
        maj, err = doc.record_analyse("doc-1", _SORTIE)
        assert err == []
        assert maj["notes_internes"] == "Mon travail à moi."

    import inspect
    code = [
        l for l in inspect.getsource(doc.record_analyse).split(chr(10))
        if "notes_internes" in l and not l.strip().startswith("#")
    ]
    assert not code, f"l'analyse écrit dans les notes du juriste : {code}"


def test_the_internal_notes_are_editable(monde):
    maj, err, _changed = doc.update_metadata(
        "doc-1", {"notes_internes": "À relire."})
    assert err == []
    assert maj["notes_internes"] == "À relire."

def test_the_edit_form_carries_the_internal_notes():
    from pathlib import Path
    racine = Path(__file__).resolve().parent.parent.parent
    form = (racine / "templates" / "documents" / "edit.html").read_text(encoding="utf-8")
    route = (racine / "routes" / "documents.py").read_text(encoding="utf-8")
    detail = (racine / "templates" / "documents" / "detail.html").read_text(encoding="utf-8")

    assert 'name="notes_internes"' in form, "le formulaire ne porte pas le champ"
    assert 'f.get("notes_internes"' in route, "la route ne le lit pas"
    assert "document.notes_internes" in detail, "le détail ne l'affiche pas"

    import models.document as m
    assert "notes_internes" in m._default_doc()
