"""Règles web et modèles du fidéicommis : bénéficiaire art. 58, client de la facture, attestation art. 56 2° et virement à deux volets."""

import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from unittest import mock

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import fee_payment, trust
    from models import settings as settings_model
    import routes.admin_ledger as admin_ledger_routes
    import routes.dossiers as dossiers_routes
    import routes.invoices as invoices_routes
    import routes.trust as trust_routes

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402
from tz import to_mtl  # noqa: E402
from utils.format_fr import format_cents_fr  # noqa: E402
from utils.icons import ms  # noqa: E402

UTC = timezone.utc
LAWYER = "Me Jason Poirier Lavoie"
FIRM = "Poirier Lavoie, avocat"


def _d(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, tzinfo=UTC)


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n == "dav.sync")
            and getattr(m, "db", None) is not None]


def _freeze(monkeypatch, iso: str = "2026-09-20T16:00:00+00:00") -> None:
    from utils import deadlines as dl

    frozen = datetime.fromisoformat(iso)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is None else frozen.astimezone(tz)

    monkeypatch.setattr(dl, "datetime", _Clock)


@pytest.fixture
def fake(monkeypatch):
    _freeze(monkeypatch)
    f = install(monkeypatch, *_fake_modules())
    f.seed("settings/cabinet", {"nom": LAWYER, "organisation": FIRM})
    f.seed("trust_accounts/acc1", {
        "id": "acc1", "name": "Général", "status": "actif",
        "account_type": "général", "book_balance": 0, "bank_balance": 0,
        "etag": "t0",
    })
    f.seed("dossiers/dos1", {
        "id": "dos1", "file_number": "2026-001", "title": "T c. X",
        "status": "actif", "client_ids": ["c1", "c2"],
        "clients": [{"id": "c1", "name": "Jean Tremblay"},
                    {"id": "c2", "name": "Marie Roy"}],
        "trust_balance": 0, "trust_balance_by_client": {},
        "trust_cleared_by_client": {},
    })
    f.seed("admin_accounts/ops1", {
        "id": "ops1", "name": "Opérations", "status": "actif",
        "account_type": "opérations", "ledger_balance": 0, "etag": "a0",
    })
    for iid, number, status in (("inv1", "2026-F040", "envoyée"),
                                ("inv3", "2026-F042", "brouillon")):
        f.seed(f"invoices/{iid}", {
            "id": iid, "invoice_number": number, "dossier_id": "dos1",
            "dossier_file_number": "2026-001", "client_id": "c1",
            "client_name": "Jean Tremblay", "status": status, "total": 100000,
            "retainer_applied": 0, "amount_due": 100000, "amount_paid": 0,
            "paid_date": None, "etag": f"{iid}-e0",
        })
    for cid, name in (("c1", "Jean Tremblay"), ("c2", "Marie Roy")):
        receipt, errs = trust.create_transaction(_entry(
            direction="recette", purpose="dépôt_client", amount=200000,
            counterparty=name, client_id=cid, date=_d(2026, 9, 2)))
        assert errs == [], errs
        _, errs = trust.clear_transaction(receipt["id"], _d(2026, 9, 2))
        assert errs == [], errs
    return f


@pytest.fixture
def client(fake):
    app = Flask(
        __name__,
        template_folder=str(_ATHENA / "templates"),
        static_folder=str(_ATHENA / "static"),
    )
    app.secret_key = "t"
    app.jinja_env.globals.update(csrf_token=lambda: "tok", ms=ms, csp_nonce="n")
    app.jinja_env.filters.update(
        to_mtl=to_mtl,
        cents_fr=lambda c: format_cents_fr(c) if c is not None else "",
        jsattr=lambda v: v,
    )
    for bp in (trust_routes.trust_bp, invoices_routes.invoices_bp,
               admin_ledger_routes.admin_bp, dossiers_routes.dossiers_bp):
        app.register_blueprint(bp)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = "u1"
        s["user_email"] = "test@example.com"
        s["expires_at"] = datetime(2099, 1, 1, tzinfo=UTC)
    return c


def _entry(**over) -> dict:
    d = {
        "account_id": "acc1", "direction": "déboursé", "amount": 10000,
        "purpose": "déboursé_tiers", "method": "chèque", "counterparty": "Huissier X",
        "dossier_id": "dos1", "client_id": "c1", "date": _d(2026, 9, 10),
        "description": "", "reference": "",
    }
    d.update(over)
    return d


def _form(**over) -> dict:
    f = {
        "account_id": "acc1", "direction": "déboursé", "amount": "100,00",
        "purpose": "déboursé_tiers", "method": "chèque",
        "counterparty": "Huissier X", "dossier_id": "dos1", "client_id": "c1",
        "date": "2026-09-10", "reference": "", "description": "",
    }
    f.update(over)
    return f


def _fee_form(**over) -> dict:
    return _form(**{
        "purpose": "virement_honoraires", "amount": "600,00",
        "counterparty": FIRM, "invoice_number": "2026-F040",
        "admin_account_id": "ops1", **over,
    })


def _registers(fake) -> tuple:
    return (fake.peek_collection("trust_transactions"),
            fake.peek_collection("admin_transactions"),
            fake.peek_collection("invoices"),
            fake.peek("dossiers/dos1"))


def _html(resp) -> str:
    return resp.get_data(as_text=True).replace("&#39;", "'")



def test_d24_le_formulaire_n_offre_plus_le_virement_inter_dossiers(client):
    html = _html(client.get("/fideicommis/nouvelle"))
    select = html[html.index('name="purpose"'):]
    select = select[:select.index("</select>")]
    offered = re.findall(r'<option value="([^"]+)"', select)
    assert "virement_inter_dossiers" not in offered
    assert "correction" not in offered
    assert set(offered) == set(trust.VALID_PURPOSES) - {
        trust.REVERSAL_PURPOSE, trust.TRANSFER_PURPOSE}
    assert ("s'inscrit par l'écran <a href=\"/fideicommis/virement\"" in html
            and "« Virement inter-dossiers »</a>" in html)


def test_d24_la_creation_publique_refuse_le_virement_inter_dossiers(fake, client):
    before = _registers(fake)
    report: dict = {}
    entry, errs = trust.create_transaction(
        _entry(purpose="virement_inter_dossiers"), _report_out=report)
    assert entry is None
    assert errs == [trust._ABORT_MESSAGES["virement_inter_dossiers_réservé"]]
    assert report.get("reason") == "virement_inter_dossiers_réservé"
    resp = client.post("/fideicommis/", data=_form(purpose="virement_inter_dossiers"))
    assert resp.status_code == 400
    assert "Virement inter-dossiers" in _html(resp)
    assert trust._ABORT_MESSAGES["virement_inter_dossiers_réservé"] in _html(resp)
    assert _registers(fake) == before


def test_d24_le_virement_a_deux_volets_reste_le_chemin(fake):
    legs, errs = trust.create_inter_dossier_transfer(
        "acc1", "dos1", "c1", "dos1", "c2", 5000, "réaffectation", "virement", "")
    assert errs == [], errs
    transfers = [t for t in fake.peek_collection("trust_transactions").values()
                 if t["purpose"] == trust.TRANSFER_PURPOSE]
    assert len(transfers) == 2
    assert {t["direction"] for t in transfers} == {"recette", "déboursé"}


@pytest.mark.parametrize("purpose, direction", [
    ("dépôt_client", "déboursé"), ("avance_honoraires", "déboursé"),
    ("remise_client", "recette"), ("déboursé_tiers", "recette"),
])
def test_d24_un_objet_qui_contredit_le_sens_est_refuse_au_web(fake, client, purpose, direction):
    before = _registers(fake)
    resp = client.post("/fideicommis/", data=_form(purpose=purpose, direction=direction))
    assert resp.status_code == 400
    assert trust._ABORT_MESSAGES["objet_sens_incohérent"] in _html(resp)
    assert _registers(fake) == before


@pytest.mark.parametrize("purpose", ["règlement", "autre"])
@pytest.mark.parametrize("direction", ["recette", "déboursé"])
def test_d24_un_objet_ambigu_va_dans_les_deux_sens(fake, client, purpose, direction):
    resp = client.post("/fideicommis/", data=_form(purpose=purpose, direction=direction))
    assert resp.status_code == 302, _html(resp)


def test_d24_le_refus_nomme_les_quatre_objets_depuis_la_carte_du_modele():
    text = trust._ABORT_MESSAGES["objet_sens_incohérent"]
    for purpose in trust.PURPOSE_DIRECTIONS:
        assert f"« {trust.PURPOSE_LABELS[purpose]} »" in text, purpose


def test_d24_le_formulaire_porte_la_carte_du_modele_pour_regler_le_sens(client):
    """Le sens suit la carte du modèle transmise dans un bloc de données JSON non exécutable."""
    import json

    html = client.get("/fideicommis/nouvelle").get_data(as_text=True)
    block = re.search(
        r'<script type="application/json" id="trust-purpose-directions">(.*?)</script>',
        html, re.S)
    assert block is not None
    assert json.loads(block.group(1)) == {
        **trust.PURPOSE_DIRECTIONS, trust.FEE_PAYMENT_PURPOSE: "déboursé"}
    assert "$watch('purpose'" in html



def test_d23_le_formulaire_offre_les_deux_noms_du_profil(client):
    html = _html(client.get("/fideicommis/nouvelle"))
    i = html.index("Bénéficiaire du paiement d'honoraires")
    block = html[i:html.index("</select>", i)]
    assert re.findall(r'<option value="([^"]+)"', block) == [FIRM, LAWYER]
    assert ':disabled="purpose !== \'virement_honoraires\'"' in block
    free = html[html.index('name="counterparty" required'):]
    free = free[:free.index(">")]
    assert ':disabled="purpose === \'virement_honoraires\'"' in free


def _payee_selected(html: str) -> list:
    i = html.index("Bénéficiaire du paiement d'honoraires")
    block = html[i:html.index("</select>", i)]
    return re.findall(r'<option value="([^"]+)" selected>', block)


def test_d23_sur_un_cheque_l_avocat_est_prechoisi(fake, client):
    """Art. 58 : le défaut suit le mode (avocat pour chèque, cabinet pour virement) tout en conservant une saisie postée."""
    assert _payee_selected(_html(client.get("/fideicommis/nouvelle"))) == [FIRM]

    for method, expected in (("chèque", LAWYER), ("virement", FIRM)):
        form = {k: v for k, v in _fee_form(method=method,
                                            invoice_number="2026-F042").items()
                if k != "counterparty"}
        resp = client.post("/fideicommis/", data=form)
        assert resp.status_code == 400
        assert _payee_selected(_html(resp)) == [expected]
    resp = client.post("/fideicommis/", data=_fee_form(
        method="virement", invoice_number="2026-F042", counterparty=LAWYER))
    assert resp.status_code == 400
    assert _payee_selected(_html(resp)) == [LAWYER]


def test_d23_un_autre_beneficiaire_est_refuse_au_formulaire(fake, client):
    before = _registers(fake)
    resp = client.post("/fideicommis/", data=_fee_form(counterparty="Jean Tremblay"))
    assert resp.status_code == 400
    html = _html(resp)
    assert "art. 58" in html and f"« {FIRM} » ou « {LAWYER} »" in html
    assert _registers(fake) == before


def test_d23_le_beneficiaire_choisi_est_inscrit_comme_le_profil_l_ecrit(fake, client):
    resp = client.post("/fideicommis/", data=_fee_form(
        counterparty=LAWYER.upper(), amount="100,00"))
    assert resp.status_code == 302, _html(resp)
    fees = [t for t in fake.peek_collection("trust_transactions").values()
            if t["purpose"] == trust.FEE_PAYMENT_PURPOSE]
    assert [t["counterparty"] for t in fees] == [LAWYER]


class _Controls(HTMLParser):
    """Extrait les contrôles soumis par un navigateur en excluant les éléments sous ``<template>`` (Alpine ``x-for``)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.controls: list = []
        self._select = None
        self._template = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "template":
            self._template += 1
        elif self._template:
            return
        elif tag in ("input", "textarea") and a.get("name"):
            if a.get("type") in ("checkbox", "radio") and "checked" not in a:
                return
            self.controls.append({"name": a["name"], "attrs": a,
                                  "value": a.get("value", "")})
        elif tag == "select" and a.get("name"):
            self._select = {"name": a["name"], "attrs": a, "value": None,
                            "chosen": False}
            self.controls.append(self._select)
        elif tag == "option" and self._select is not None:
            if "selected" in a or self._select["value"] is None:
                if not self._select["chosen"]:
                    self._select["value"] = a.get("value", "")
                    self._select["chosen"] = "selected" in a

    def handle_endtag(self, tag):
        if tag == "template":
            self._template -= 1
        elif tag == "select":
            self._select = None


def test_d23_le_paiement_construit_depuis_le_formulaire_n_a_qu_un_beneficiaire(
        fake, client):
    """Le formulaire ne soumet qu'un seul champ ``counterparty`` (le sélecteur) en paiement d'honoraires."""
    from werkzeug.datastructures import MultiDict

    page = client.get("/fideicommis/nouvelle?dossier_id=dos1").get_data(as_text=True)
    start = page.index('<form method="post" action="/fideicommis/"')
    parser = _Controls()
    parser.feed(page[start:page.index("</form>", start)])
    browser = {"purpose": "virement_honoraires", "direction": "déboursé",
               "amount": "100,00", "method": "virement", "date": "2026-09-10",
               "dossier_id": "dos1", "client_id": "c1",
               "invoice_number": "2026-F040", "admin_account_id": "ops1"}
    posted = MultiDict()
    for control in parser.controls:
        disabled = control["attrs"].get(":disabled", "")
        if disabled == "purpose === 'virement_honoraires'" or "disabled" in control["attrs"]:
            continue
        assert disabled in ("", "purpose !== 'virement_honoraires'"), disabled
        posted.add(control["name"], browser.get(control["name"], control["value"] or ""))
    assert posted.getlist("counterparty") == [FIRM]
    resp = client.post("/fideicommis/", data=posted)
    assert resp.status_code == 302, (re.findall(r"<li>(.*?)</li>", _html(resp)),
                                     sorted(posted.items(multi=True)))
    fees = [t for t in fake.peek_collection("trust_transactions").values()
            if t["purpose"] == trust.FEE_PAYMENT_PURPOSE]
    assert [t["counterparty"] for t in fees] == [FIRM]


def test_d23_un_profil_sans_nom_le_dit_au_formulaire(fake, client):
    fake.seed("settings/cabinet", {"nom": "", "organisation": ""})
    html = _html(client.get("/fideicommis/nouvelle"))
    assert "ne nomme ni l'avocat ni le cabinet" in html
    form = {k: v for k, v in _fee_form().items() if k != "counterparty"}
    before = _registers(fake)
    resp = client.post("/fideicommis/", data=form)
    assert resp.status_code == 400
    html = _html(resp)
    assert fee_payment._MESSAGES["bénéficiaires_honoraires_inconnus"] in html
    assert trust._ABORT_MESSAGES["contrepartie_requise"] not in html
    assert _registers(fake) == before


def test_d23_un_paiement_sans_beneficiaire_nomme_les_noms_acceptes(fake):
    fake.reset_logs()
    report: dict = {}
    _, errs = fee_payment.create_fee_payment(
        _entry(purpose="virement_honoraires", invoice_id="inv1", counterparty="  "),
        admin_account_id="ops1", _report_out=report)
    assert errs == [fee_payment._message(
        "bénéficiaire_honoraires_invalide", f"« {FIRM} » ou « {LAWYER} »")]
    assert report == {"reason": "bénéficiaire_honoraires_invalide", "side": "paiement"}
    read = [path for record in fake.reads for path in record.paths]
    assert read == ["settings/cabinet"], read


def test_d23_un_profil_illisible_refuse_au_formulaire(fake, client, monkeypatch):
    """Une panne de lecture du profil refuse l'envoi en modèle tout en laissant le sélecteur d'affichage ouvert."""
    fake.seed("settings/cabinet", {"nom": LAWYER, "organisation": ""})
    server = fake._fake_server
    real = server.batch_get_documents

    def failing(request, metadata=None, **kw):
        if any(d.endswith("/settings/cabinet") for d in request["documents"]):
            raise RuntimeError("firestore indisponible")
        return real(request, metadata=metadata, **kw)

    monkeypatch.setattr(server, "batch_get_documents", failing)
    before = _registers(fake)
    assert FIRM == settings_model.ORGANISATION_SEED
    resp = client.post("/fideicommis/", data=_fee_form(
        counterparty=FIRM, amount="100,00"))
    assert resp.status_code == 400
    assert fee_payment._PROFILE_UNREADABLE in _html(resp)
    assert _registers(fake) == before



def test_d21_la_facture_d_un_autre_client_est_refusee_en_ligne(fake, client):
    before = _registers(fake)
    resp = client.post("/fideicommis/", data=_fee_form(client_id="c2"))
    assert resp.status_code == 400
    assert "Location" not in resp.headers
    html = _html(resp)
    message = trust._ABORT_MESSAGES["facture_autre_client"]
    assert message in html
    errors = html[html.index("bg-red-50"):]
    errors = errors[:errors.index("</div>")]
    for word in ("Jean Tremblay", "Marie Roy", "600,00"):
        assert word not in errors, word
    assert _registers(fake) == before


def test_d21_le_client_facture_paie_toujours(fake, client):
    resp = client.post("/fideicommis/", data=_fee_form(client_id="c1"))
    assert resp.status_code == 302, _html(resp)
    assert "avertissement" not in resp.headers["Location"]
    assert fake.peek("invoices/inv1")["amount_paid"] == 60000


def _invoice_without_client(fake) -> None:
    doc = fake.peek("invoices/inv1")
    doc.update(client_id="", client_name="")
    fake.external_write("invoices/inv1", doc)


def test_d21_une_facture_sans_client_est_refusee_en_ligne(fake, client):
    _invoice_without_client(fake)
    before = _registers(fake)
    message = trust._ABORT_MESSAGES["facture_sans_client"]
    for cid in ("c1", "c2"):
        resp = client.post("/fideicommis/", data=_fee_form(client_id=cid))
        assert resp.status_code == 400, cid
        assert "Location" not in resp.headers
        html = _html(resp)
        assert message in html
        errors = html[html.index("bg-red-50"):]
        errors = errors[:errors.index("</div>")]
        for word in ("Jean Tremblay", "Marie Roy", "600,00"):
            assert word not in errors, word
    assert _registers(fake) == before


def test_d21_une_facture_sans_client_paie_quand_le_dossier_n_en_a_qu_un(fake, client):
    dossier = fake.peek("dossiers/dos1")
    dossier.update(client_ids=["c1"],
                   clients=[{"id": "c1", "name": "Jean Tremblay"}])
    fake.external_write("dossiers/dos1", dossier)
    _invoice_without_client(fake)
    resp = client.post("/fideicommis/", data=_fee_form(client_id="c1"))
    assert resp.status_code == 302, _html(resp)
    assert fake.peek("invoices/inv1")["amount_paid"] == 60000



def test_d20_le_refus_d_une_facture_non_envoyee_au_formulaire(fake, client):
    before = _registers(fake)
    resp = client.post("/fideicommis/", data=_fee_form(invoice_number="2026-F042"))
    assert resp.status_code == 400
    html = _html(resp)
    assert trust._ABORT_MESSAGES["facture_non_émise"] in html
    assert "envoyée par le juriste" in html
    assert "update_invoice" not in html and "romouv" not in html
    assert _registers(fake) == before



def _escape_css(cls: str) -> str:
    b = "\\"
    for raw, esc in ((b, b * 2), (":", b + ":"), (".", b + "."),
                     ("/", b + "/"), ("[", b + "["), ("]", b + "]")):
        cls = cls.replace(raw, esc)
    return cls


def test_le_formulaire_n_emploie_que_des_classes_compilees(fake, client):
    pages = [client.get("/fideicommis/nouvelle").get_data(as_text=True),
             client.post("/fideicommis/", data=_fee_form(client_id="c2")).get_data(as_text=True)]
    fake.seed("settings/cabinet", {"nom": "", "organisation": ""})
    pages.append(client.get("/fideicommis/nouvelle").get_data(as_text=True))
    classes = set()
    for html in pages:
        # Target entry form rather than sidebar sign-out form.
        start = html.index('<form method="post" action="/fideicommis/"')
        form = html[start:html.index("</form>", start)]
        assert 'name="purpose"' in form and 'name="counterparty"' in form
        classes |= {c for block in re.findall(r'class="([^"]+)"', form)
                    for c in block.split()}
    css = next(_ATHENA.glob("static/vendor/app.*.css")).read_text(encoding="utf-8")
    absent = []
    for c in sorted(classes):
        needle = "." + _escape_css(c)
        hits = [m.end() for m in re.finditer(re.escape(needle), css)]
        if not any(i >= len(css) or not (css[i].isalnum() or css[i] in "-_\\")
                   for i in hits):
            absent.append(c)
    assert classes and not absent, absent



def _fee_of(fake) -> dict:
    (fee,) = [t for t in fake.peek_collection("trust_transactions").values()
              if t["purpose"] == trust.FEE_PAYMENT_PURPOSE]
    return fee


def test_lot8_le_virement_inter_dossiers_garde_sa_reference(fake, client):
    assert 'name="reference"' in _html(client.get("/fideicommis/virement"))
    fake.seed("dossiers/dos2", {
        "id": "dos2", "file_number": "2026-002", "title": "U c. Y",
        "status": "actif", "client_ids": ["c3"],
        "clients": [{"id": "c3", "name": "Paul Fictif"}],
        "trust_balance": 0, "trust_balance_by_client": {},
        "trust_cleared_by_client": {},
    })
    resp = client.post("/fideicommis/virement", data={
        "account_id": "acc1", "from_dossier_id": "dos1", "from_client_id": "c1",
        "to_dossier_id": "dos2", "to_client_id": "c3", "amount": "100,00",
        "method": "virement", "description": "instruction", "reference": "VIR-42"})
    assert resp.status_code == 302, _html(resp)[:400]
    legs = [t for t in fake.peek_collection("trust_transactions").values()
            if t["purpose"] == trust.TRANSFER_PURPOSE]
    assert len(legs) == 2 and {t["reference"] for t in legs} == {"VIR-42"}


def test_lot8_le_paiement_d_honoraires_mene_a_sa_recette(fake, client):
    resp = client.post("/fideicommis/", data=_fee_form(counterparty=LAWYER, amount="100,00"))
    assert resp.status_code == 302, _html(resp)
    fee = _fee_of(fake)
    (recette,) = [r for r in fake.peek_collection("admin_transactions").values()
                  if r.get("trust_transaction_id") == fee["id"]]
    link = f'href="/administration/{recette["id"]}"'
    assert link in _html(client.get(f"/fideicommis/{fee['id']}"))
    _, errs = fee_payment.reverse_fee_payment(fee["id"], "Saisie en double")
    assert errs == [], errs
    (rev,) = [t for t in fake.peek_collection("trust_transactions").values()
              if t.get("reverses_id") == fee["id"]]
    assert link in _html(client.get(f"/fideicommis/{rev['id']}"))
    others = [t for t in fake.peek_collection("trust_transactions").values()
              if t["purpose"] == "dépôt_client"]
    assert "Recette au compte d'administration" not in _html(
        client.get(f"/fideicommis/{others[0]['id']}"))


def test_lot8_une_lecture_en_echec_dit_indisponible(fake, client, monkeypatch):
    from models import admin_ledger as al

    resp = client.post("/fideicommis/", data=_fee_form(counterparty=LAWYER, amount="100,00"))
    assert resp.status_code == 302, _html(resp)
    fee = _fee_of(fake)

    def broken(*_a, **_k):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(al, "list_by_trust_transaction", broken)
    resp = client.get(f"/fideicommis/{fee['id']}")
    assert resp.status_code == 200
    assert "Recette au compte d'administration : indisponible." in _html(resp)
