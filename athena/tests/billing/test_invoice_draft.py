"""Modification partielle d'un brouillon de facture (notes, échéance, adresse) et absence de payment_terms."""

import ast
import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from html import unescape
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from jinja2 import nodes

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import concurrency
    from models import invoice as invoice_model
    import routes.admin_ledger as admin_ledger_routes
    import routes.dossiers as dossiers_routes
    import routes.invoices as invoices_routes
    import routes.parties as parties_routes

from flask import Flask  # noqa: E402
from google.cloud.firestore_v1.transaction import Transaction  # noqa: E402

from tests._fake_firestore import install  # noqa: E402
# Match first-party module and template sweep scope.
from tests.billing.test_invoice_balance_authority import (  # noqa: E402
    _JINJA, _rel, python_sources, template_sources,
)
from tz import to_mtl  # noqa: E402
from utils.format_fr import format_cents_fr  # noqa: E402
from utils.icons import ms  # noqa: E402

UTC = timezone.utc
WHEN = datetime(2026, 6, 15, tzinfo=UTC)
INV = "inv1"
PATH = f"invoices/{INV}"
ETAG = "aaaaaaaa-1111-4222-8333-444444444444"
RIVAL = "bbbbbbbb-1111-4222-8333-444444444444"
_MONEY = ("subtotal_fees", "subtotal_expenses", "subtotal", "gst_amount",
          "qst_amount", "total", "retainer_applied", "amount_due",
          "amount_paid", "gst_number", "qst_number", "invoice_number",
          "status", "client_id", "client_name", "date")


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n == "dav.sync")
            and getattr(m, "db", None) is not None]


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch, *_fake_modules())


def _invoice(fake, **over) -> dict:
    doc = {
        **invoice_model._default_doc(),
        "id": INV, "invoice_number": "2026-F031", "dossier_id": "d1",
        "dossier_file_number": "2026-001", "dossier_title": "T c. L",
        "client_id": "p1", "client_name": "Jean Tremblay",
        "billing_address": {"name": "Jean Tremblay", "street": "1 rue Ancienne",
                            "unit": "", "city": "Laval", "province": "QC",
                            "postal_code": ""},
        "date": WHEN, "due_date": datetime(2026, 7, 15, tzinfo=UTC),
        "status": "brouillon",
        "subtotal_fees": 30000, "subtotal": 30000, "gst_amount": 1500,
        "qst_amount": 2993, "total": 34493, "amount_due": 34493,
        "gst_number": "123456789 RT0001", "qst_number": "1234567890 TQ0001",
        "notes": "Premier jet", "created_via": "web",
        "etag": ETAG, "created_at": WHEN, "updated_at": WHEN,
    }
    doc.update(over)
    fake.seed(PATH, doc)
    fake.seed(f"{PATH}/lineitems/li1", {
        "id": "li1", "type": "fee", "source_id": "te1", "date": WHEN,
        "description": "Rédaction", "hours": 1.0, "rate": 30000,
        "amount": 30000, "taxable": True})
    return fake.peek(PATH)


def _partie(fake, **over) -> None:
    doc = {"id": "p1", "type": "individual", "first_name": "Jean",
           "last_name": "Tremblay", "work_address_street": "450 rue Neuve",
           "work_address_city": "Montréal", "work_address_province": "Québec",
           "work_address_postal_code": "H3B 1A7"}
    doc.update(over)
    fake.seed("parties/p1", doc)


def _writes(fake) -> list:
    return [op for c in fake.commits for op in c.ops]


def _edit(changes, **kw):
    kw.setdefault("expected_etag", ETAG)
    return invoice_model.update_invoice_draft(INV, changes, **kw)



def test_un_brouillon_se_corrige(fake):
    _invoice(fake)
    doc, errors, changed = _edit({
        "notes": "  Merci de votre confiance.  ",
        "due_date": "2026-08-01",
    })
    assert errors == [], errors
    assert changed == ["due_date", "notes"]
    stored = fake.peek(PATH)
    assert stored["notes"] == "Merci de votre confiance."
    assert stored["due_date"] == datetime(2026, 8, 1, tzinfo=UTC)
    assert stored["etag"] != ETAG and doc["etag"] == stored["etag"]
    assert stored["updated_via"] == "script"
    assert stored["created_via"] == "web"


def test_la_correction_est_une_mise_a_jour_partielle_aux_cles_epinglees(
    fake, monkeypatch,
):
    """``update_invoice_draft`` issues a partial ``update()`` of changed keys and provenance stamp only."""
    before = _invoice(fake)
    staged = []
    real_update = Transaction.update

    def _spy(self, reference, field_updates, option=None):
        staged.append((reference.path, set(field_updates)))
        return real_update(self, reference, field_updates, option=option)

    monkeypatch.setattr(Transaction, "update", _spy)
    fake.reset_logs()
    _edit({"notes": "Autre"})
    assert staged == [(PATH, {"notes", "updated_at", "etag", "updated_via"})]
    (commit,) = fake.commits
    assert commit.ops == (("update", PATH),)
    after = fake.peek(PATH)
    for key in _MONEY:
        assert after[key] == before[key], key
    assert list(fake.peek_collection(f"{PATH}/lineitems")) == ["li1"]


@pytest.mark.parametrize("status", ["envoyée", "en_retard", "payée", "annulée"])
def test_seul_un_brouillon_se_corrige(fake, status):
    before = _invoice(fake, status=status)
    doc, errors, changed = _edit({"notes": "Tardif"})
    assert doc is None and changed == []
    assert errors == [invoice_model.draft_edit_refusal(before)]
    assert "brouillon" in errors[0] or "annulée" in errors[0]
    assert fake.peek(PATH) == before


def test_un_champ_hors_liste_est_refuse_par_son_nom(fake):
    before = _invoice(fake)
    doc, errors, _ = _edit({"notes": "x", "total": 1, "status": "payée"})
    assert doc is None
    assert "status, total" in errors[0]
    assert fake.peek(PATH) == before


def test_une_demande_vide_est_refusee(fake):
    _invoice(fake)
    assert _edit({})[1] == ["Aucune modification demandée."]



@pytest.mark.parametrize("changes, needle", [
    ({"notes": "x" * 1501}, "1500 caractères"),
    ({"notes": "si a < b et b > c"}, "chevrons"),
    ({"payment_terms": "Payable à réception."},
     "Champ non modifiable sur un brouillon : payment_terms."),
    ({"notes": 12}, "chaîne"),
    ({"due_date": ""}, "requise"),
    ({"due_date": None}, "requise"),
    ({"due_date": "15/07/2026"}, "invalide"),
    ({"due_date": "2026-06-01"}, "précède"),
])
def test_une_valeur_inacceptable_est_refusee_et_rien_n_est_ecrit(
    fake, changes, needle,
):
    before = _invoice(fake)
    doc, errors, changed = _edit(changes)
    assert doc is None and changed == []
    assert any(needle in e for e in errors), errors
    assert fake.peek(PATH) == before


def test_une_valeur_inchangee_n_est_pas_rejugee(fake):
    """Unchanged fields are neither re-validated nor rewritten so legacy drafts remain editable."""
    long_notes = "n" * 1800
    _invoice(fake, notes=long_notes)
    _, errors, changed = _edit({"notes": long_notes, "due_date": "2026-08-01"})
    assert errors == [] and changed == ["due_date"]
    assert fake.peek(PATH)["notes"] == long_notes
    _, errors, _ = _edit({"notes": long_notes + "!"}, expected_etag=None)
    assert "1500 caractères" in errors[0]


def test_une_facture_payee_n_est_pas_renvoyee_a_une_annulation_impossible():
    refusal = invoice_model.draft_edit_refusal({"status": "payée"})
    assert "brouillon" in refusal and "annul" not in refusal
    assert "aucun paiement" in invoice_model.draft_edit_refusal(
        {"status": "envoyée"})


def test_des_notes_vides_s_effacent(fake):
    _invoice(fake)
    _, errors, changed = _edit({"notes": ""})
    assert errors == [] and changed == ["notes"]
    assert fake.peek(PATH)["notes"] == ""


def test_une_echeance_egale_a_la_date_est_permise(fake):
    _invoice(fake)
    _, errors, _ = _edit({"due_date": "2026-06-15"})
    assert errors == []


# Un navigateur soumet chaque retour à la ligne d'un <textarea> en CRLF ; le
# connecteur (import_invoice) et les scripts stockent LF.
_LF = "Ligne un\nLigne deux\nLigne trois"


def test_un_texte_renvoye_par_le_navigateur_n_est_pas_un_changement(fake):
    """Browser CRLF newlines equal stored LF text and report zero changed fields."""
    _invoice(fake, notes=_LF)
    _, errors, changed = _edit({
        "notes": _LF.replace("\n", "\r\n"),
        "due_date": "2026-08-01",
    })
    assert errors == [] and changed == ["due_date"]
    stored = fake.peek(PATH)
    assert stored["notes"] == _LF


def test_une_note_importee_proche_du_plafond_ne_bloque_pas_une_autre_correction(
    fake,
):
    """CRLF expansion on unchanged notes must not trip length caps during unrelated field edits."""
    notes = "\n".join(["x" * 99] * 15)
    assert len(notes) == 1499
    _invoice(fake, notes=notes)
    _, errors, changed = _edit({
        "notes": notes.replace("\n", "\r\n"), "due_date": "2026-08-01"})
    assert errors == [] and changed == ["due_date"]
    assert fake.peek(PATH)["notes"] == notes


def test_un_vrai_changement_s_ecrit_en_lf_et_se_compte_comme_il_se_lit(fake):
    """Changed notes normalize CRLF to LF on save and measure length using visible character count."""
    _invoice(fake)
    typed = "\r\n".join(["y" * 99] * 15)
    _, errors, changed = _edit({"notes": typed})
    assert errors == [] and changed == ["notes"]
    assert fake.peek(PATH)["notes"] == typed.replace("\r\n", "\n")



def test_un_etag_perime_est_refuse_et_rien_n_est_ecrit(fake):
    before = _invoice(fake, etag=RIVAL)
    doc, errors, changed = _edit({"notes": "Écrasement"})
    assert doc is None and changed == []
    assert errors == [concurrency.STALE_ETAG_ERROR]
    assert fake.peek(PATH) == before


def test_rejouer_une_correction_deja_faite_n_est_pas_un_conflit(fake):
    """Replaying an identical edit succeeds without conflict because etag checks run after change detection."""
    _invoice(fake)
    _edit({"notes": "Version finale"})
    written = fake.peek(PATH)
    fake.reset_logs()
    doc, errors, changed = _edit({"notes": "Version finale"})
    assert errors == [] and changed == []
    assert _writes(fake) == []
    assert fake.peek(PATH) == written and doc["etag"] == written["etag"]


def test_sans_etag_attendu_rien_n_est_controle(fake):
    _invoice(fake, etag=RIVAL)
    _, errors, _ = _edit({"notes": "Sans contrôle"}, expected_etag=None)
    assert errors == []
    assert fake.peek(PATH)["notes"] == "Sans contrôle"


def test_un_envoi_concurrent_n_est_jamais_corrige_apres_coup(fake):
    _invoice(fake)
    fired = []

    def _rival_sends_it(info):
        if not fired and any(p == PATH for _k, p in info.ops):
            fired.append(info.index)
            rival = fake.peek(PATH)
            rival.update(status="envoyée", etag=RIVAL)
            fake.external_write(PATH, rival)

    remove = fake.add_commit_hook(_rival_sends_it)
    try:
        doc, errors, _ = _edit({"notes": "Trop tard"}, expected_etag=None)
    finally:
        remove()
    assert fired, "the rival never ran — the test proves nothing"
    assert doc is None and "brouillon" in errors[0]
    stored = fake.peek(PATH)
    assert stored["status"] == "envoyée" and stored["notes"] == "Premier jet"



def test_rafraichir_l_adresse_prend_la_fiche_actuelle_dans_la_transaction(fake):
    _invoice(fake)
    _partie(fake)
    fake.reset_logs()
    _, errors, changed = _edit({}, refresh_billing_address=True)
    assert errors == [] and changed == ["billing_address"]
    assert fake.peek(PATH)["billing_address"] == {
        "name": "Jean Tremblay", "street": "450 rue Neuve", "unit": "",
        "city": "Montréal", "province": "Québec", "postal_code": "H3B 1A7"}
    assert any(r.transactional and "parties/p1" in r.paths
               for r in fake.reads), "the client must be read IN the transaction"


def test_une_adresse_inchangee_n_ecrit_rien(fake):
    _partie(fake)
    same = invoice_model.billing_address_from(fake.peek("parties/p1"))
    _invoice(fake, billing_address=same)
    fake.reset_logs()
    _, errors, changed = _edit({}, refresh_billing_address=True)
    assert errors == [] and changed == [] and _writes(fake) == []


def test_un_client_introuvable_ne_vide_jamais_l_adresse(fake):
    before = _invoice(fake)
    doc, errors, _ = _edit({"notes": "x"}, refresh_billing_address=True)
    assert doc is None and "introuvable" in errors[0]
    assert fake.peek(PATH) == before


def test_une_facture_sans_client_n_a_rien_a_rafraichir(fake):
    before = _invoice(fake, client_id="")
    _, errors, _ = _edit({}, refresh_billing_address=True)
    assert "pas de client" in errors[0]
    assert fake.peek(PATH) == before


def test_une_panne_pendant_le_rafraichissement_n_ecrit_rien(fake, monkeypatch):
    before = _invoice(fake)
    _partie(fake)

    def _boom(_partie_doc):
        raise RuntimeError("panne")

    monkeypatch.setattr(invoice_model, "billing_address_from", _boom)
    doc, errors, _ = _edit({"notes": "x"}, refresh_billing_address=True)
    assert doc is None and "Rien n'a été enregistré" in errors[0]
    assert fake.peek(PATH) == before



def test_une_correction_laisse_les_noms_des_champs_jamais_leurs_valeurs(
    fake, caplog,
):
    caplog.set_level("INFO", logger="pallas.invoice")
    _invoice(fake)
    _partie(fake)
    _edit({"notes": "Secret du client"}, refresh_billing_address=True)
    (event,) = [r.json_fields for r in caplog.records
                if r.name == "pallas.invoice"]
    assert event["event"] == "invoice_draft_updated"
    assert event["fields_changed"] == ["billing_address", "notes"]
    assert event["billing_refreshed"] is True
    assert "Secret" not in str(event) and "Neuve" not in str(event)

    caplog.clear()
    _edit({"notes": "Encore"})
    refused = [r.json_fields for r in caplog.records
               if r.name == "pallas.invoice"][-1]
    assert (refused["operation"], refused["reason"]) == ("draft", "stale_etag")



@pytest.fixture
def client(fake):
    app = Flask(__name__, template_folder=str(_ATHENA / "templates"),
                static_folder=str(_ATHENA / "static"))
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms,
                                 csp_nonce="n")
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
        s["email"] = "test@example.com"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return c


_ETAG_INPUT = re.compile(r'name="expected_etag" value="([^"]*)"')


def test_la_page_montre_le_brouillon_tel_qu_il_est_stocke(fake, client):
    _invoice(fake)
    html = client.get(f"/factures/{INV}/brouillon").get_data(as_text=True)
    assert _ETAG_INPUT.findall(html) == [ETAG]
    assert "Premier jet" in html
    assert 'value="2026-07-15"' in html
    assert "1 rue Ancienne" in html
    assert "ne se modifient pas" in html


def test_la_page_d_une_facture_envoyee_renvoie_a_sa_fiche(fake, client):
    _invoice(fake, status="envoyée")
    resp = client.get(f"/factures/{INV}/brouillon")
    assert resp.status_code == 302
    loc = urlparse(resp.location)
    assert loc.path == f"/factures/{INV}"
    assert "Seul un brouillon se modifie" in parse_qs(loc.query)["erreur"][0]


def test_enregistrer_revient_a_la_fiche(fake, client):
    _invoice(fake)
    _partie(fake)
    resp = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "notes": "Revue", "due_date": "2026-07-30",
        "refresh_billing_address": "on"})
    assert resp.status_code == 302
    assert urlparse(resp.location).path == f"/factures/{INV}"
    stored = fake.peek(PATH)
    assert stored["notes"] == "Revue"
    assert stored["billing_address"]["street"] == "450 rue Neuve"
    assert stored["updated_via"] == "web"


def test_une_facture_envoyee_entre_temps_renvoie_a_sa_fiche_avec_le_motif(
    fake, client,
):
    _invoice(fake, status="envoyée")
    resp = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "notes": "Revue", "due_date": "2026-07-30"})
    assert resp.status_code == 302
    assert "erreur" in parse_qs(urlparse(resp.location).query)


def test_la_page_ne_reecrit_pas_des_notes_que_le_navigateur_renvoie_en_crlf(
    fake, client,
):
    _invoice(fake, notes=_LF)
    resp = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "notes": _LF.replace("\n", "\r\n"),
        "due_date": "2026-07-30"})
    assert resp.status_code == 302
    stored = fake.peek(PATH)
    assert stored["notes"] == _LF
    assert stored["due_date"] == datetime(2026, 7, 30, tzinfo=UTC)


def test_un_envoi_sans_le_champ_notes_ne_les_efface_pas(fake, client):
    """Missing ``notes`` field in a partial POST omits the key rather than passing '' (which erases)."""
    _invoice(fake)
    resp = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "due_date": "2026-07-30"})
    assert resp.status_code == 302
    stored = fake.peek(PATH)
    assert stored["notes"] == "Premier jet"
    assert stored["due_date"] == datetime(2026, 7, 30, tzinfo=UTC)


def test_un_refus_d_un_envoi_partiel_rend_les_valeurs_stockees(fake, client):
    _invoice(fake)
    html = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "due_date": "2026-06-01"},
    ).get_data(as_text=True)
    assert "précède" in html
    assert "Premier jet" in html
    assert 'value="2026-06-01"' in html


def test_la_fiche_offre_la_correction_sur_un_brouillon_seulement(fake, client):
    _invoice(fake)
    link = f'href="/factures/{INV}/brouillon"'
    assert link in client.get(f"/factures/{INV}").get_data(as_text=True)
    _invoice(fake, status="envoyée")
    assert link not in client.get(f"/factures/{INV}").get_data(as_text=True)


def test_la_fiche_dit_quand_claude_a_cree_la_facture(fake, client):
    _invoice(fake)
    assert "créée par Claude" not in client.get(
        f"/factures/{INV}").get_data(as_text=True)
    _invoice(fake, created_via="mcp")
    assert "créée par Claude" in client.get(
        f"/factures/{INV}").get_data(as_text=True)
    assert "créée par Claude" in client.get(
        f"/factures/{INV}/brouillon").get_data(as_text=True)


def _compiled_css() -> str:
    return next(_ATHENA.glob("static/vendor/app.*.css")).read_text(
        encoding="utf-8")


def _absent_classes(classes: set[str], css: str) -> list[str]:
    absent = []
    for c in sorted(classes):
        needle = "." + c.replace(":", r"\:").replace("/", r"\/").replace(
            ".", r"\.")
        hits = [m.end() for m in re.finditer(re.escape(needle), css)]
        if not any(i >= len(css) or not (css[i].isalnum() or css[i] in "-_\\")
                   for i in hits):
            absent.append(c)
    return absent


def test_la_page_et_ses_ajouts_n_emploient_que_des_classes_compilees(
    fake, client,
):
    """Draft edit markup and fiche additions use compiled Tailwind classes only."""
    _invoice(fake, created_via="mcp")
    pages = client.get(f"/factures/{INV}/brouillon").get_data(as_text=True)
    pages += client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": RIVAL, "notes": "x",
        "due_date": "2026-07-30"}).get_data(as_text=True)
    def _content(page: str) -> str:
        start = page.index('<div class="max-w-3xl')
        return page[start:page.index("</form>", start)]

    body = "".join(_content(p) for p in pages.split("<!DOCTYPE")[1:])
    detail = client.get(f"/factures/{INV}").get_data(as_text=True)
    start = detail.index("Modifier le brouillon")
    body += detail[detail.rindex("<a", 0, start):start]
    chip = detail.index("créée par Claude")
    body += detail[detail.rindex("<span", 0, chip):chip]
    classes = {c for attr in re.findall(r'class="([^"]+)"', body)
               for c in attr.split() if "{" not in c}
    assert {"bg-indigo-600", "bg-amber-50", "rounded-full"} <= classes
    assert not _absent_classes(classes, _compiled_css())

_RETIRED = "payment_terms"
_LEGACY_TERMS = "Payable sous 45 jours — CONDITIONS-HÉRITÉES-Z7"
_IN_2031 = {"date": datetime(2031, 6, 15, tzinfo=UTC),
            "due_date": datetime(2031, 7, 15, tzinfo=UTC)}


def _legacy(fake, **over) -> dict:
    return _invoice(fake, **{_RETIRED: _LEGACY_TERMS, **_IN_2031, **over})


def _main(page: str) -> str:
    """The page's own content: base.html's menus link « Conditions
    d'utilisation », which is not this field."""
    start = page.index("<main ")
    return page[start:page.index("</main>", start)]


def test_un_brouillon_qui_porte_encore_ses_conditions_se_corrige_sans_y_toucher(
    fake, monkeypatch,
):
    _legacy(fake)
    staged = []
    real_update = Transaction.update

    def _spy(self, reference, field_updates, option=None):
        staged.append(set(field_updates))
        return real_update(self, reference, field_updates, option=option)

    monkeypatch.setattr(Transaction, "update", _spy)
    _, errors, changed = _edit({"notes": "Revue", "due_date": "2031-08-01"})
    assert errors == [] and changed == ["due_date", "notes"]
    assert staged == [{"notes", "due_date", "updated_at", "etag",
                       "updated_via"}]
    stored = fake.peek(PATH)
    assert stored["notes"] == "Revue"
    assert stored[_RETIRED] == _LEGACY_TERMS


def test_une_facture_qui_porte_encore_ses_conditions_ne_les_montre_jamais(
    fake, client,
):
    _legacy(fake)
    for url in (f"/factures/{INV}", f"/factures/{INV}/brouillon"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        page = unescape(resp.get_data(as_text=True))
        assert "CONDITIONS-HÉRITÉES" not in page, url
        main = _main(page)
        assert "Premier jet" in main, url
        assert "Conditions" not in main, url
        assert _RETIRED not in main, url


def test_une_page_d_avant_le_retrait_qui_envoie_encore_les_conditions(
    fake, client,
):
    _legacy(fake)
    resp = client.post(f"/factures/{INV}/brouillon", data={
        "expected_etag": ETAG, "notes": "Revue", "due_date": "2031-07-30",
        _RETIRED: "Payable à réception."})
    assert resp.status_code == 302
    assert urlparse(resp.location).path == f"/factures/{INV}"
    stored = fake.peek(PATH)
    assert stored["notes"] == "Revue"
    assert stored["due_date"] == datetime(2031, 7, 30, tzinfo=UTC)
    assert stored[_RETIRED] == _LEGACY_TERMS


def _python_reads(source: str) -> list[int]:
    """Locate Python code references to ``payment_terms`` outside comments and docstrings."""
    lines = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant):
            hit = node.value == _RETIRED
        elif isinstance(node, ast.Name):
            hit = _RETIRED in node.id.lower()
        elif isinstance(node, ast.Attribute):
            hit = _RETIRED in node.attr.lower()
        elif isinstance(node, ast.alias):
            hit = _RETIRED in node.name.lower()
        elif isinstance(node, (ast.keyword, ast.arg)):
            hit = _RETIRED in (node.arg or "").lower()
        else:
            continue
        if hit:
            lines.add(node.lineno)
    return sorted(lines)


def _template_reads(source: str) -> list[int]:
    """Locate Jinja AST and markup references to ``payment_terms`` outside comments."""
    lines = set()
    for node in _JINJA.parse(source).find_all(
            (nodes.Getattr, nodes.Name, nodes.Const, nodes.TemplateData)):
        if isinstance(node, nodes.Getattr):
            hit = _RETIRED in node.attr.lower()
        elif isinstance(node, nodes.Name):
            hit = _RETIRED in node.name.lower()
        elif isinstance(node, nodes.Const):
            hit = node.value == _RETIRED
        else:
            hit = _RETIRED in node.data
        if hit:
            lines.add(node.lineno)
    return sorted(lines)


def test_aucun_module_ni_gabarit_ne_lit_plus_les_conditions():
    """AST and Jinja sweep confirming ``payment_terms`` has no remaining first-party readers."""
    modules = {_rel(p): p for p in python_sources()}
    templates = {_rel(p): p for p in template_sources()}
    assert {"models/invoice.py", "routes/invoices.py", "mcp/handlers.py",
            "mcp/tools.py", "mcp/output_schemas.py"} <= set(modules)
    assert {f"templates/invoices/{n}.html"
            for n in ("create", "draft_form", "detail")} <= set(templates)
    findings = [f"{rel}:{line}" for rel, p in sorted(modules.items())
                for line in _python_reads(p.read_text(encoding="utf-8"))]
    findings += [f"{rel}:{line}" for rel, p in sorted(templates.items())
                 for line in _template_reads(p.read_text(encoding="utf-8"))]
    assert findings == [], "\n".join(findings)


_PLANTED_PYTHON = {
    "get": 'x = invoice.get("payment_terms", "")\n',
    "subscript": 'data["payment_terms"] = ""\n',
    "dict_key": 'row = {"payment_terms": terms}\n',
    "getattr": 'x = getattr(invoice, "payment_terms")\n',
    "import": "from models.invoice import DEFAULT_PAYMENT_TERMS\n",
    "keyword": "ctx.update(payment_terms_max=500)\n",
    "attribute": "x = invoice_model.DRAFT_PAYMENT_TERMS_MAX_LENGTH\n",
    "parameter": "def show(payment_terms):\n    return 1\n",
}
_INNOCENT_PYTHON = {
    "docstring": '"""The retired ``payment_terms`` is never read."""\n',
    "comment": "x = 1  # payment_terms is retired\n",
    "prose": 'x = "Conditions de paiement"\n',
}
_PLANTED_TEMPLATES = {
    "getattr": "{{ invoice.payment_terms }}",
    "getitem": "{{ invoice['payment_terms'] }}",
    "markup": '<textarea name="payment_terms"></textarea>',
    "name": "{{ form_payment_terms }}",
    "test": "{% if default_payment_terms %}x{% endif %}",
}
_INNOCENT_TEMPLATES = {
    "comment": "{# invoice.payment_terms : retirées #}<p>x</p>",
    "prose": "<p>Conditions de paiement</p>",
}


@pytest.mark.parametrize("name", sorted(_PLANTED_PYTHON))
def test_une_lecture_plantee_en_python_est_prise(name):
    assert _python_reads(_PLANTED_PYTHON[name]) != [], name


@pytest.mark.parametrize("name", sorted(_INNOCENT_PYTHON))
def test_une_mention_en_prose_python_ne_l_est_pas(name):
    assert _python_reads(_INNOCENT_PYTHON[name]) == [], name


@pytest.mark.parametrize("name", sorted(_PLANTED_TEMPLATES))
def test_une_lecture_plantee_dans_un_gabarit_est_prise(name):
    assert _template_reads(_PLANTED_TEMPLATES[name]) != [], name


@pytest.mark.parametrize("name", sorted(_INNOCENT_TEMPLATES))
def test_une_mention_en_prose_dans_un_gabarit_ne_l_est_pas(name):
    assert _template_reads(_INNOCENT_TEMPLATES[name]) == [], name


_INVOICE_TEMPLATES = pathlib.Path(__file__).resolve().parent.parent.parent / "templates" / "invoices"


@pytest.mark.parametrize("name", ["create.html", "draft_form.html"])
def test_the_notes_hint_says_they_stay_internal(name):
    src = (_INVOICE_TEMPLATES / name).read_text(encoding="utf-8")
    assert "Notes internes — non imprimées sur la note d'honoraires" in src
    assert "imprimées sur la facture" not in src
