"""Comprehensive tests for bilingual (FR/EN) client portal, emails, and Teams invites."""

from __future__ import annotations

import ast
import importlib
import io
import json
import os
import re
import string
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

_ATHENA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ATHENA)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")
os.environ.setdefault("PORTAIL_SECRET_KEY", "test-portail-secret")

with mock.patch("google.cloud.firestore.Client"):
    import routes.hearings as rh
    import routes.reception as rc
    import routes.settings as rs
    import routes.taches_portail as tp
    from mcp import handlers
    from models import (
        portail_disponibilites,
        portail_invitation as pi,
        rendez_vous_reglages as m_rv,
    )
    from routes._helpers import theme_context
    from services import portail_emission, rendez_vous

import client.app as client_app  # noqa: E402
from client import limiter  # noqa: E402
from client.i18n import COOKIE_NAME, STRINGS, VALID_LANGS, js_bundle, tr  # noqa: E402
from client.services import invitations as client_invitations  # noqa: E402
from client.services import stockage, taches  # noqa: E402
from config import Config  # noqa: E402
from security import init_security  # noqa: E402
from tests._fake_firestore import FakeFirestore, install  # noqa: E402
from tz import mtl_to_utc, to_mtl  # noqa: E402
from utils import client_lang, courriel, graph_teams  # noqa: E402
from utils.format_en import format_date_en  # noqa: E402
from utils.format_fr import format_cents_fr  # noqa: E402
from utils.html_attr import jsattr  # noqa: E402
from utils.icons import ms  # noqa: E402
from utils.markdown_docx import markdown_to_safe_html  # noqa: E402
from utils.rendez_vous_defaults import default_agenda_for_hearing_type  # noqa: E402
from utils.validators import format_phone_display  # noqa: E402

UTC = timezone.utc


class _FakeBlob:
    def __init__(self, name: str, data: bytes | None = None):
        self.name = name
        self._data = data
        self.size = len(data) if data is not None else 0

    def exists(self) -> bool:
        return self._data is not None

    def download_as_bytes(self) -> bytes:
        assert self._data is not None
        return self._data

    def upload_from_string(
        self, data, content_type: str = "", if_generation_match=None
    ) -> None:
        self._data = data.encode("utf-8") if isinstance(data, str) else data
        self.size = len(self._data)


class _FakeBucket:
    def __init__(self):
        self._blobs: dict[str, _FakeBlob] = {}

    def blob(self, name: str) -> _FakeBlob:
        if name not in self._blobs:
            self._blobs[name] = _FakeBlob(name, None)
        return self._blobs[name]

    def put_json(self, name: str, payload: dict) -> None:
        self.blob(name).upload_from_string(
            json.dumps(payload, ensure_ascii=False, default=str)
        )

    def get_json(self, name: str) -> dict | None:
        blob = self._blobs.get(name)
        if not blob or not blob.exists():
            return None
        return json.loads(blob.download_as_bytes())


def _build_main_app() -> Flask:
    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.config["REQUIRE_MFA"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["RATELIMIT_ENABLED"] = False
    app.config["AUTHORIZED_USER_EMAIL"] = "test@example.com"
    app.config["RECAPTCHA_ENTERPRISE_SITE_KEY"] = ""
    init_security(app)
    app.jinja_env.filters["to_mtl"] = to_mtl
    app.jinja_env.filters["phone"] = format_phone_display
    app.jinja_env.filters["cents_fr"] = (
        lambda c: format_cents_fr(c) if c is not None else ""
    )
    app.jinja_env.filters["jsattr"] = jsattr
    app.jinja_env.filters["markdown"] = markdown_to_safe_html
    app.jinja_env.globals["ms"] = ms
    app.jinja_env.globals["firebase_api_key"] = "clef-test"
    app.jinja_env.globals["firebase_project_id"] = "test-project"
    app.jinja_env.globals["firebase_app_id"] = "1:2:web:3"
    app.context_processor(theme_context)
    app.context_processor(lambda: {"reception_badge": 0})
    app.register_blueprint(rh.hearings_bp)
    app.register_blueprint(rc.reception_bp)
    app.register_blueprint(rs.settings_bp)
    return app


def _login_main(client) -> None:
    with client.session_transaction() as sess:
        sess["user_id"] = "avocat-1"
        sess["expires_at"] = datetime.now(UTC) + timedelta(hours=2)


def _portal_session(client, inv_id: str, email: str = "client@exemple.com") -> None:
    with client.session_transaction() as sess:
        sess["inv_id"] = inv_id
        sess["uid"] = "fb-u1"
        sess["email"] = email


@pytest.fixture()
def env(monkeypatch):
    for modname in (
        "dav.sync",
        "mcp.write_support",
        "models.dossier",
        "models.hearing",
        "models.partie",
        "models.rendez_vous_reglages",
        "models.portail_invitation",
        "models.portail_disponibilites",
        "models.settings",
    ):
        importlib.import_module(modname)
    modules = [
        m
        for name, m in sorted(sys.modules.items())
        if (name.startswith("models.") or name in ("dav.sync", "mcp.write_support"))
        and getattr(m, "db", None) is not None
    ]
    main_db = install(monkeypatch, *modules)
    portail_db = FakeFirestore()
    bucket = _FakeBucket()

    monkeypatch.setattr(pi, "_pdb", lambda: portail_db)
    monkeypatch.setattr(client_invitations, "_pdb", lambda: portail_db)
    monkeypatch.setattr(tp, "_bucket", lambda: bucket)
    monkeypatch.setattr(stockage, "_bucket", lambda: bucket)
    monkeypatch.setattr(rc, "_bucket", lambda: bucket)
    monkeypatch.setattr(
        portail_emission.storage,
        "bucket",
        lambda *_args, **_kwargs: bucket,
    )

    monkeypatch.setattr(Config, "TEAMS_REUNIONS_ACTIF", True)
    monkeypatch.setattr(Config, "teams_configured", lambda: True)
    monkeypatch.setattr(Config, "bookings_configured", lambda: True)
    monkeypatch.setattr(Config, "graph_configured", lambda: True)
    monkeypatch.setattr(Config, "BOOKINGS_JURISTE_UPN", "lawyer@firm.example")
    monkeypatch.setattr(Config, "BOOKINGS_JURISTE_OBJECT_ID", "obj-1")
    monkeypatch.setattr(Config, "FEATURE_INTAKE", True)
    monkeypatch.setattr(Config, "PORTAIL_RDV_ACTIF", True)
    monkeypatch.setattr(Config, "FIRM_NAME", "Cabinet Poirier Lavoie")
    monkeypatch.setattr(Config, "FIRM_PHONE", "(514) 737-2525")

    monkeypatch.setattr(graph_teams, "lire_plages_occupees", lambda _s, _e: [])
    monkeypatch.setattr(taches, "signaler", lambda *_a, **_kw: None)

    emails: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        courriel,
        "envoyer",
        lambda to, subject, body, **_kw: emails.append((to, subject, body)),
    )
    monkeypatch.setattr(portail_emission, "preparer_utilisateur_portail", lambda _e: [])
    monkeypatch.setattr(
        portail_emission,
        "_generer_lien",
        lambda _email, inv_id, langue="fr": (
            f"https://portail.example/entree?i={inv_id}&oobCode=CODE123&lang={langue}"
        ),
    )
    return main_db, portail_db, bucket, emails


@pytest.fixture()
def portal_app(monkeypatch):
    monkeypatch.setenv("FIRM_NAME", "Cabinet Poirier Lavoie")
    monkeypatch.setenv("FIRM_PHONE", "(514) 737-2525")
    with mock.patch("utils.tracing_setup.init_app"):
        with mock.patch.object(client_app, "_init_firebase"):
            app = client_app.create_portail_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["PORTAIL_RDV_ACTIF"] = True
    limiter.enabled = False
    yield app
    limiter.enabled = True


@pytest.fixture()
def main_app():
    return _build_main_app()


def _seed_dispo(portail_db: FakeFirestore, slot: datetime) -> None:
    portail_db.seed(
        f"{portail_disponibilites.COLLECTION}/{portail_disponibilites.DOC_ID}",
        {
            "updated_at": datetime.now(UTC),
            "horizon_jours": 60,
            "delai_minimum_heures": 24,
            "preavis_modification_heures": 24,
            "types_rdv": [
                {
                    "cle": "consultation",
                    "libelle": "Consultation initiale",
                    "libelle_en": "Initial consultation",
                    "duree_minutes": 30,
                    "public": True,
                }
            ],
            "creneaux_par_duree": {
                "30": [slot.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")]
            },
        },
    )


def _plat(html: str) -> str:
    return " ".join(html.split())


# ── 1. i18n integrity & portal import boundary ────────────────────────────


def test_client_i18n_fr_en_key_and_placeholder_parity():
    assert set(STRINGS.keys()) == set(VALID_LANGS)
    fr_keys = set(STRINGS["fr"].keys())
    en_keys = set(STRINGS["en"].keys())
    assert fr_keys == en_keys

    fmt = string.Formatter()
    for key in fr_keys:
        fr_val = STRINGS["fr"][key]
        en_val = STRINGS["en"][key]
        assert fr_val.strip(), key
        assert en_val.strip(), key
        fr_fields = {fname for _, fname, _, _ in fmt.parse(fr_val) if fname is not None}
        en_fields = {fname for _, fname, _, _ in fmt.parse(en_val) if fname is not None}
        assert fr_fields == en_fields, f"placeholder mismatch on {key}"

    for page in ("entree", "documents", "ouverture", "rdv_public", "rendez_vous"):
        assert set(js_bundle(page, "fr").keys()) == set(js_bundle(page, "en").keys())


def test_client_i18n_imports_no_main_service_modules():
    src = Path(_ATHENA, "client", "i18n.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in ("models", "config", "security", "routes", "services")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in ("models", "config", "security", "routes", "services")


# ── 2. All 11 outbound emails unilingual (FR vs EN) + archival PDF in FR ──


def test_all_11_outbound_emails_unilingual_and_accuse_pdf_french(main_app, env):
    main_db, portail_db, bucket, emails = env
    slot = mtl_to_utc(datetime(2026, 7, 6, 10, 0))
    _seed_dispo(portail_db, slot)
    en_doc_id = ""

    for lang in ("fr", "en"):
        emails.clear()
        with main_app.test_request_context():
            # 1) Invitation — documents
            inv_doc, err1, _ = portail_emission.emettre_invitation(
                "documents", f"doc_{lang}@exemple.ca",
                client_name="Jean Client",
                display_label="2026-001",
                langue=lang,
            )
            assert err1 == [] and inv_doc is not None
            if lang == "en":
                en_doc_id = inv_doc["id"]
            subj_doc, body_doc = emails[-1][1], _plat(emails[-1][2])
            assert f"lang={lang}" in body_doc
            if lang == "en":
                assert subj_doc.startswith("Document transmission")
                assert "upload my documents" in body_doc
                assert "Transmission de documents" not in body_doc
            else:
                assert subj_doc.startswith("Transmission de documents")
                assert "transmettre mes documents" in body_doc
                assert "Document transmission" not in body_doc

            # 2) Invitation — intake (ouverture)
            inv_int, err2, _ = portail_emission.emettre_invitation(
                "intake", f"int_{lang}@exemple.ca",
                client_name="Jean Client",
                display_label="Opening" if lang == "en" else "Ouverture",
                langue=lang,
            )
            assert err2 == [] and inv_int is not None
            subj_int, body_int = emails[-1][1], _plat(emails[-1][2])
            assert f"lang={lang}" in body_int
            if lang == "en":
                assert subj_int.startswith("Opening of your file")
                assert "complete the opening form" in body_int
                assert "Ouverture de votre dossier" not in body_int
            else:
                assert subj_int.startswith("Ouverture de votre dossier")
                assert "remplir le formulaire d'ouverture" in body_int
                assert "complete the opening form" not in body_int

            # 3) Invitation — rdv invite
            inv_rdv, err3, _ = portail_emission.emettre_invitation(
                "rdv", f"rdv_{lang}@exemple.ca",
                client_name="Jean Client",
                type_rdv_cle="consultation",
                duree_minutes=30,
                langue=lang,
            )
            assert err3 == [] and inv_rdv is not None
            subj_rdv, body_rdv = emails[-1][1], _plat(emails[-1][2])
            assert f"lang={lang}" in body_rdv
            if lang == "en":
                assert subj_rdv.startswith("Scheduling your appointment")
                assert "choose a time slot" in body_rdv
                assert "choisir un créneau" not in body_rdv
            else:
                assert subj_rdv.startswith("Planification de votre rendez-vous")
                assert "choisir un créneau" in body_rdv
                assert "choose a time slot" not in body_rdv

            # 4) Public RDV email verification
            rdv_label = "Initial consultation" if lang == "en" else "Consultation initiale"
            inv_verif = {
                "id": f"inv-verif-{lang}",
                "type": "rdv",
                "rdv_mode": "public",
                "email": f"pub_{lang}@exemple.ca",
                "client_name": "Claire Client",
                "display_label": rdv_label,
                "type_rdv_cle": "consultation",
                "type_rdv_libelle": rdv_label,
                "duree_minutes": 30,
                "slot_debut_utc": slot,
                "slot_fin_utc": slot + timedelta(minutes=30),
                "statut": "envoyée",
                "etat_rdv": "en_attente_courriel",
                "langue": lang,
                "resend_count": 0,
                "preavis_modification_heures": 24,
                "expires_at": slot + timedelta(days=7),
            }
            portail_db.seed(f"invitations/inv-verif-{lang}", inv_verif)
            subj_v, body_v = portail_emission.corps_invitation_pour(
                inv_verif, f"https://portail.example/entree?i=inv-verif-{lang}&lang={lang}"
            )
            body_v = _plat(body_v)
            if lang == "en":
                assert subj_v.startswith("Verification of your appointment request")
                assert "verify my email and hold this time slot" in body_v
                assert "vérifier mon courriel" not in body_v
            else:
                assert subj_v.startswith("Vérification de votre demande de rendez-vous")
                assert "vérifier mon courriel et retenir le créneau" in body_v
                assert "verify my email and hold this time slot" not in body_v

            # 5) Portal RDV management resend email (_invitation_rdv_gestion.html)
            inv_gestion = {**inv_verif, "etat_rdv": "a_confirmer"}
            subj_g, body_g = portail_emission.corps_invitation_pour(
                inv_gestion, f"https://portail.example/entree?i=inv-verif-{lang}&lang={lang}"
            )
            body_g = _plat(body_g)
            if lang == "en":
                assert subj_g.startswith("Managing your appointment")
                assert "manage my appointment" in body_g
                assert "gérer mon rendez-vous" not in body_g
            else:
                assert subj_g.startswith("Gestion de votre rendez-vous")
                assert "gérer mon rendez-vous" in body_g
                assert "manage my appointment" not in body_g

            # 6) Public RDV held acknowledgment (_accuse_rdv_public.html)
            subj_pub, body_pub = tp._corps_rdv_email(
                "reception/_accuse_rdv_public.html",
                (
                    f"Appointment request received — {rdv_label}"
                    if lang == "en"
                    else f"Demande de rendez-vous reçue — {rdv_label}"
                ),
                inv_verif,
                slot_debut_dt=slot,
            )
            body_pub = _plat(body_pub)
            if lang == "en":
                assert subj_pub.startswith("Appointment request received")
                assert "has been held in your name pending review" in body_pub
                assert "retenu à votre nom" not in body_pub
            else:
                assert subj_pub.startswith("Demande de rendez-vous reçue")
                assert "retenu à votre nom en attendant l'examen" in body_pub
                assert "has been held in your name pending review" not in body_pub

            # 7) Portal RDV confirmation email (_confirmation_rdv_portail.html)
            subj_c, body_c = tp._corps_rdv_email(
                "reception/_confirmation_rdv_portail.html",
                (
                    f"Appointment confirmed — {rdv_label}"
                    if lang == "en"
                    else f"Rendez-vous confirmé — {rdv_label}"
                ),
                inv_gestion,
                slot_debut_dt=slot,
            )
            body_c = _plat(body_c)
            if lang == "en":
                assert subj_c.startswith("Appointment confirmed")
                assert "July 6, 2026" in body_c
                assert "Rendez-vous confirmé" not in body_c
            else:
                assert subj_c.startswith("Rendez-vous confirmé")
                assert "6 juillet 2026" in body_c
                assert "Appointment confirmed" not in body_c

            # 8) Portal RDV client cancellation email (_annulation_rdv_portail.html)
            subj_ca, body_ca = tp._corps_rdv_email(
                "reception/_annulation_rdv_portail.html",
                (
                    f"Cancellation confirmed — {rdv_label}"
                    if lang == "en"
                    else f"Confirmation d'annulation — {rdv_label}"
                ),
                inv_gestion,
                slot_debut_dt=slot,
            )
            body_ca = _plat(body_ca)
            if lang == "en":
                assert subj_ca.startswith("Cancellation confirmed")
                assert "has been cancelled at your request" in body_ca
                assert "annulé à votre demande" not in body_ca
            else:
                assert subj_ca.startswith("Confirmation d'annulation")
                assert "annulé à votre demande" in body_ca
                assert "has been cancelled at your request" not in body_ca

            # 9) Portal RDV lawyer refusal email (_refus_rdv_portail.html)
            ok_ref, warn_ref = portail_emission.envoyer_refus_rdv_portail(
                {
                    "client_email": f"pub_{lang}@exemple.ca",
                    "client_nom": "Claire Client",
                    "title": rdv_label,
                    "start_datetime": slot,
                    "client_language": lang,
                },
                lang=lang,
            )
            assert ok_ref and not warn_ref
            subj_rf, body_rf = emails[-1][1], _plat(emails[-1][2])
            if lang == "en":
                assert "Regarding your appointment request" in subj_rf
                assert "No mandate or lawyer-client relationship" in body_rf
                assert "aucun mandat" not in body_rf.lower()
            else:
                assert "Suite à votre demande de rendez-vous" in subj_rf
                assert "aucun mandat" in body_rf.lower()
                assert "No mandate or lawyer-client relationship" not in body_rf

            # 10) Document submission receipt email (_accuse_bordereau)
            inv_acc = portail_db.peek(f"invitations/{inv_doc['id']}")
            subj_acc, body_acc = tp._corps_accuse(
                inv_acc,
                [{"name": "contract.pdf", "size_gcs": 2048, "sha512": "a" * 128}],
                slot,
                None,
                None,
            )
            body_acc = _plat(body_acc)
            if lang == "en":
                assert "Acknowledgment of receipt" in subj_acc
                assert "ACKNOWLEDGMENT OF RECEIPT" in body_acc
                assert "TRANSMITTED FILES" in body_acc
                assert "ACCUSÉ DE RÉCEPTION" not in body_acc
                assert "FICHIERS TRANSMIS" not in body_acc
            else:
                assert "Accusé de réception" in subj_acc
                assert "ACCUSÉ DE RÉCEPTION" in body_acc
                assert "FICHIERS TRANSMIS" in body_acc
                assert "ACCUSÉ DE RÉCEPTION /" not in body_acc
                assert "ACKNOWLEDGMENT OF RECEIPT" not in body_acc

            # 11) Intake submission confirmation email (_confirmation_intake)
            subj_ci, body_ci = tp._corps_confirmation_intake(slot, lang=lang)
            body_ci = _plat(body_ci)
            if lang == "en":
                assert "Confirmation of receipt — file opening form" in subj_ci
                assert "CONFIRMATION OF RECEIPT" in body_ci
                assert "Automatic technical confirmation" in body_ci
                assert "CONFIRMATION DE RÉCEPTION" not in body_ci
                assert "Confirmation technique automatique" not in body_ci
            else:
                assert "Confirmation de réception — formulaire d'ouverture" in subj_ci
                assert "CONFIRMATION DE RÉCEPTION" in body_ci
                assert "Confirmation technique automatique" in body_ci
                assert "CONFIRMATION OF RECEIPT" not in body_ci
                assert "Automatic technical confirmation" not in body_ci

    # Archival PDF remains French even for an English invitation
    assert en_doc_id
    mc = main_app.test_client()
    _login_main(mc)
    pdf_resp = mc.get(f"/reception/invitations/{en_doc_id}/accuse.pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.mimetype == "application/pdf"
    from pypdf import PdfReader
    pdf_text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(io.BytesIO(pdf_resp.data)).pages
    )
    assert "ACCUSÉ DE RÉCEPTION" in pdf_text or "Bordereau" in pdf_text
    assert "ACKNOWLEDGMENT OF RECEIPT" not in pdf_text


# ── 3. Teams, Bookings & MCP bilingual behavior ───────────────────────────


def test_teams_bookings_and_mcp_use_client_language(main_app, env, monkeypatch):
    main_db, portail_db, _bucket, _emails = env
    slot = mtl_to_utc(datetime(2026, 7, 8, 14, 0))
    _seed_dispo(portail_db, slot)

    # Direct Graph Teams payload check: en-ca spoken tag + EN notices
    graph_posts = []
    graph_patches = []
    monkeypatch.setattr(
        graph_teams.graph,
        "graph_post",
        lambda path, json_body=None, headers=None: (
            graph_posts.append((path, json_body))
            or {"id": "EVT-EN", "iCalUId": "UID-EN", "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/en1"}}
        ),
    )
    monkeypatch.setattr(
        graph_teams.graph,
        "graph_get",
        lambda path, params=None: {"value": [{"id": "OM-EN"}]},
    )
    monkeypatch.setattr(
        graph_teams.graph,
        "graph_patch",
        lambda path, json_body=None: graph_patches.append((path, json_body)) or {},
    )

    res = graph_teams.creer_reunion_teams(
        sujet="Consultation — Jean Client",
        debut_utc=slot,
        fin_utc=slot + timedelta(minutes=30),
        ordre_du_jour="00:00 Welcome",
        courriels_invites=("en@exemple.ca",),
        transaction_id="tx-en-1",
        lang="en",
    )
    assert res["graph_event_id"] == "EVT-EN"
    assert res["options_appliquees"] is True
    ev_payload = graph_posts[0][1]
    assert ev_payload["onlineMeetingProvider"] == "teamsForBusiness"
    assert "Timed agenda" in ev_payload["body"]["content"]
    assert "AI-assisted note-taking" in ev_payload["body"]["content"]
    assert "Ordre du jour" not in ev_payload["body"]["content"]
    assert graph_patches[0][1]["meetingSpokenLanguageTag"] == "en-ca"

    cancel_posts = []
    monkeypatch.setattr(
        graph_teams.graph,
        "graph_post",
        lambda path, json_body=None, headers=None: cancel_posts.append((path, json_body)) or {},
    )
    graph_teams.annuler_reunion_teams("EVT-EN", lang="en")
    assert cancel_posts[0][1] == {"Comment": "Appointment cancelled."}

    # Hearing routes with teams_lang=en persist client_language and cancel in EN
    main_db.seed(
        "dossiers/d-en",
        {"id": "d-en", "file_number": "2026-EN1", "title": "English Case", "client_ids": ["p-en"]},
    )
    main_db.seed(
        "parties/p-en",
        {"id": "p-en", "type": "individual", "first_name": "Jane", "last_name": "Doe", "email": "jane@ex.com", "language": "en-CA"},
    )
    mc = main_app.test_client()
    _login_main(mc)
    r_new = mc.get("/audiences/new?dossier_id=d-en").get_data(as_text=True)
    assert "x-model=\"teamsLang\"" in r_new

    created_teams = []
    monkeypatch.setattr(
        rh.graph_teams,
        "creer_reunion_teams",
        lambda **kw: created_teams.append(kw) or {
            "graph_event_id": "EVT-H-EN",
            "graph_ical_uid": "UID-H-EN",
            "join_url": "https://teams.microsoft.com/l/meetup-join/hen",
            "online_meeting_id": "OM-H-EN",
            "options_appliquees": True,
        },
    )
    r_create = mc.post("/audiences/", data={
        "title": "Initial Consultation",
        "start_date": "2026-11-24",
        "start_time": "10:00",
        "end_time": "11:00",
        "hearing_type": "consultation",
        "status": "confirmée",
        "modalite": "visioconférence",
        "dossier_id": "d-en",
        "dossier_display": "2026-EN1",
        "generer_teams": "on",
        "teams_lang": "en",
        "teams_attendee_emails": "jane@ex.com",
        "teams_agenda": "",
        "reminder_minutes": "1440",
    })
    assert r_create.status_code == 302
    assert created_teams[0]["lang"] == "en"
    assert "Preliminary check" in created_teams[0]["ordre_du_jour"]
    created_h = [
        snap.to_dict()
        for snap in main_db.collection("hearings").stream()
        if (snap.to_dict() or {}).get("graph_event_id") == "EVT-H-EN"
    ][0]
    assert created_h["client_language"] == "en"

    # Cancelling via edit forwards lang="en"
    cancelled_teams = []
    monkeypatch.setattr(
        rh.graph_teams,
        "annuler_reunion_teams",
        lambda gid, motif="", lang="fr": cancelled_teams.append((gid, lang)),
    )
    mc.post(f"/audiences/{created_h['id']}", data={
        "title": "Initial Consultation",
        "start_date": "2026-11-24",
        "start_time": "10:00",
        "end_time": "11:00",
        "hearing_type": "consultation",
        "status": "annulée",
        "modalite": "visioconférence",
        "dossier_id": "d-en",
        "etag": created_h["etag"],
    })
    assert cancelled_teams == [("EVT-H-EN", "en")]

    # MCP decide_rendez_vous refuser in EN uses REFUS_MOTIF_EN
    main_db.seed("hearings/h-mcp", {
        "id": "h-mcp", "title": "Bookings", "hearing_type": "consultation",
        "status": "confirmée", "source": "bookings", "confirmation": "à_confirmer",
        "start_datetime": slot, "end_datetime": slot + timedelta(hours=1),
        "all_day": False, "graph_event_id": "EVT-MCP",
        "client_email": "jane@ex.com", "client_nom": "Jane Doe",
        "vevent_uid": "v-mcp", "etag": "etag-mcp", "dossier_id": "",
    })
    bookings_cancels = []
    monkeypatch.setattr(
        rendez_vous.graph_calendrier,
        "annuler_reservation",
        lambda gid, motif="": bookings_cancels.append((gid, motif)),
    )
    out = handlers.decide_rendez_vous({
        "hearing_id": "h-mcp",
        "action": "refuser",
        "expected_etag": "etag-mcp",
        "idempotency_key": "idem-en-1",
        "language": "en",
    })
    assert out["graph_cancelled"] is True
    assert out["cancellation_message"] == rendez_vous.REFUS_MOTIF_EN
    assert bookings_cancels == [("EVT-MCP", rendez_vous.REFUS_MOTIF_EN)]


# ── 4. Lawyer prefill & fail-closed required-selection rules ─────────────


def test_lawyer_language_prefill_and_fail_closed_validation(main_app, env, monkeypatch):
    main_db, _portail_db, _bucket, _emails = env
    assert client_lang.normalize_client_language("en-US") == "en"
    assert client_lang.normalize_client_language("fr-CA") == "fr"
    assert client_lang.normalize_client_language("es") == ""
    assert client_lang.resolve_parties_client_language([{"language": "en-CA"}, {"language": "en"}]) == "en"
    assert client_lang.resolve_parties_client_language([{"language": "fr"}, {"language": "en"}]) == ""
    assert client_lang.resolve_parties_client_language([{"language": "es"}]) == ""

    main_db.seed("parties/p-en", {"id": "p-en", "type": "individual", "first_name": "Jane", "last_name": "Doe", "email": "jane@ex.com", "language": "en-US"})
    main_db.seed("parties/p-es", {"id": "p-es", "type": "individual", "first_name": "Ana", "last_name": "Rios", "email": "ana@ex.com", "language": "es"})
    main_db.seed("parties/p-fr", {"id": "p-fr", "type": "individual", "first_name": "Luc", "last_name": "Roy", "email": "luc@ex.com", "language": "fr"})
    main_db.seed("dossiers/d-en", {"id": "d-en", "file_number": "2026-01", "title": "EN Dossier", "status": "actif", "client_ids": ["p-en"]})
    main_db.seed("dossiers/d-mix", {"id": "d-mix", "file_number": "2026-02", "title": "Mixed Dossier", "status": "actif", "client_ids": ["p-en", "p-fr"]})

    mc = main_app.test_client()
    _login_main(mc)

    # Matching EN contact pre-checks EN; mixed dossier or Spanish contact leaves neither checked
    html_en = mc.get("/reception/inviter?partie_id=p-en").get_data(as_text=True)
    assert re.search(r'<input type="radio" name="langue" value="en"[^>]*checked', html_en)
    html_es = mc.get("/reception/inviter?partie_id=p-es").get_data(as_text=True)
    assert not re.search(r'<input type="radio" name="langue" value="(?:fr|en)"[^>]*checked', html_es)
    html_mix = mc.get("/reception/inviter?dossier_id=d-mix").get_data(as_text=True)
    assert not re.search(r'<input type="radio" name="langue" value="(?:fr|en)"[^>]*checked', html_mix)

    # POST /reception/inviter without language refuses 400 and never calls emettre_invitation
    spy = mock.Mock()
    monkeypatch.setattr(rc.emission, "emettre_invitation", spy)
    r_no_lang = mc.post("/reception/inviter", data={"type": "documents", "email": "new@ex.com"})
    assert r_no_lang.status_code == 400
    assert client_lang.CLIENT_LANGUAGE_REQUIRED in r_no_lang.get_data(as_text=True)
    spy.assert_not_called()

    # POST /audiences/ with generer_teams=on and missing teams_lang refuses 200 and never calls Graph
    spy_graph = mock.Mock()
    monkeypatch.setattr(rh.graph_teams, "creer_reunion_teams", spy_graph)
    r_h = mc.post("/audiences/", data={
        "title": "Meet", "start_date": "2026-11-24", "start_time": "10:00", "end_time": "11:00",
        "hearing_type": "consultation", "status": "confirmée", "modalite": "visioconférence",
        "generer_teams": "on",
    })
    assert r_h.status_code == 200
    assert client_lang.CLIENT_LANGUAGE_REQUIRED in r_h.get_data(as_text=True)
    spy_graph.assert_not_called()

    # POST /reception/rdv/<hid>/confirmer & /refuser fail closed when client language is required & omitted
    slot = mtl_to_utc(datetime(2026, 7, 10, 10, 0))
    main_db.seed("hearings/h-req", {
        "id": "h-req", "title": "RDV", "hearing_type": "consultation",
        "status": "confirmée", "source": "bookings", "confirmation": "à_confirmer",
        "start_datetime": slot, "end_datetime": slot + timedelta(hours=1),
        "all_day": False, "graph_event_id": "EVT-REQ",
        "client_email": "unknown@ex.com", "client_nom": "Unknown",
        "vevent_uid": "v-req", "etag": "e-req", "dossier_id": "",
    })
    r_conf = mc.post("/reception/rdv/h-req/confirmer", data={"intake": "on", "langue_soumise": "1"})
    assert r_conf.status_code == 302
    assert "erreur=" in r_conf.headers["Location"]
    assert main_db.peek("hearings/h-req")["confirmation"] == "à_confirmer"

    bookings_spy = mock.Mock()
    monkeypatch.setattr(rendez_vous.graph_calendrier, "annuler_reservation", bookings_spy)
    r_ref = mc.post("/reception/rdv/h-req/refuser", data={"expected_etag": "e-req", "langue_soumise": "1"})
    assert r_ref.status_code == 302
    assert "erreur=" in r_ref.headers["Location"]
    bookings_spy.assert_not_called()


# ── 5. Client portal UI switcher, cookie, query preservation & flows ──────


def test_portal_switcher_cookie_oobcode_isolation_and_api_errors(portal_app, main_app, env):
    main_db, portail_db, bucket, emails = env
    now = datetime.now(UTC)

    # Direct unauthenticated requests default to French (Bill 96)
    web = portal_app.test_client()
    r_default = web.get("/entree")
    assert r_default.status_code == 200
    assert '<html lang="fr">' in r_default.get_data(as_text=True)

    # ?lang=en switches UI, sets persistent pa_portail_lang cookie, preserves oobCode & args
    r_en = web.get("/entree?mode=signIn&oobCode=SECRET99&apiKey=K1&i=inv-en-1&lang=en")
    body_en = r_en.get_data(as_text=True)
    assert '<html lang="en">' in body_en
    assert "Confirm your email address" in body_en
    set_cookie_hdr = "\n".join(r_en.headers.getlist("Set-Cookie"))
    assert f"{COOKIE_NAME}=en" in set_cookie_hdr
    assert "oobCode=SECRET99" in body_en
    assert "apiKey=K1" in body_en
    assert "lang=fr" in body_en  # switcher link back to French preserves oobCode

    # Persistent cookie keeps subsequent errors in EN
    r_404 = web.get("/does-not-exist")
    assert r_404.status_code == 404
    assert "Page not found." in r_404.get_data(as_text=True)

    # Anti-enumeration parity on /api/renvoi in EN (same reply for missing/inactive/active)
    portail_db.seed("invitations/inv-rev", {
        "id": "inv-rev", "type": "documents", "email": "rev@ex.com",
        "statut": "révoquée", "langue": "en", "resend_count": 0,
        "created_at": now, "expires_at": now + timedelta(days=5),
    })
    rep_missing = web.post("/api/renvoi", json={"courriel": "nobody@ex.com"})
    rep_revoked = web.post("/api/renvoi", json={"courriel": "rev@ex.com", "i": "inv-rev"})
    assert rep_missing.get_json() == rep_revoked.get_json()
    assert rep_missing.get_json()["message"] == tr("renvoi_constant_reply", "en")

    # Switching portal language NEVER mutates invitation["langue"] or parties contact
    main_db.seed("parties/p1", {"id": "p1", "language": "fr", "email": "p1@ex.com"})
    portail_db.seed("invitations/inv-en-intake", {
        "id": "inv-en-intake", "type": "intake", "email": "p1@ex.com",
        "partie_id": "p1", "display_label": "File Opening", "langue": "en",
        "statut": "envoyée", "expires_at": now + timedelta(days=10),
    })

    # Fresh browser client without cookie adopts invitation["langue"] == "en" automatically
    web2 = portal_app.test_client()
    _portal_session(web2, "inv-en-intake", "p1@ex.com")
    r_intake_page = web2.get("/ouverture")
    assert r_intake_page.status_code == 200
    intake_html = r_intake_page.get_data(as_text=True)
    assert '<html lang="en">' in intake_html
    assert "Client File Opening" in intake_html
    assert "I consent to Cabinet Poirier Lavoie collecting the information" in intake_html
    assert "1. Identity" in intake_html

    # Client toggles UI to French temporarily -> DB invitation["langue"] & parties["language"] unchanged
    r_toggle_fr = web2.get("/ouverture?lang=fr")
    assert '<html lang="fr">' in r_toggle_fr.get_data(as_text=True)
    assert portail_db.peek("invitations/inv-en-intake")["langue"] == "en"
    assert main_db.peek("parties/p1")["language"] == "fr"

    # Switch back to EN, submit intake -> envelope records consentement.langue_texte == "en"
    assert web2.get("/ouverture?lang=en").status_code == 200
    r_fin = web2.post("/api/intake/finaliser", json={
        "nature": "physique",
        "nom": "Tremblay",
        "occupation": "salarie",
        "telephone": "514-555-0199",
        "langue": "en",
        "consentement": True,
    })
    assert r_fin.status_code == 200
    env_keys = [k for k in bucket._blobs if k.endswith("/envelope.json")]
    assert len(env_keys) == 1
    env_doc = bucket.get_json(env_keys[0])
    assert env_doc["consentement"]["langue_texte"] == "en"

    # Toggle on /documents keeps invitation["langue"] ("fr") on emails
    portail_db.seed("invitations/inv-fr-docs", {
        "id": "inv-fr-docs", "type": "documents", "email": "frdoc@ex.com",
        "display_label": "Dossier 2026-99", "langue": "fr",
        "statut": "envoyée", "expires_at": now + timedelta(days=10),
    })
    web_doc = portal_app.test_client()
    _portal_session(web_doc, "inv-fr-docs", "frdoc@ex.com")
    assert '<html lang="en">' in web_doc.get("/documents?lang=en").get_data(as_text=True)
    bad_ext = web_doc.post("/api/televersement", json={"name": "bad.exe", "size": 100})
    assert bad_ext.status_code == 422
    assert "File type not allowed" in bad_ext.get_json()["erreur"]
    assert portail_db.peek("invitations/inv-fr-docs")["langue"] == "fr"
    with main_app.test_request_context():
        subj_doc_fr, body_doc_fr = tp._corps_accuse(
            portail_db.peek("invitations/inv-fr-docs"),
            [{"name": "a.pdf", "size_gcs": 100, "sha512": "0" * 128}],
            now,
            None,
            None,
        )
    assert "Accusé de réception" in subj_doc_fr
    assert "ACCUSÉ DE RÉCEPTION" in body_doc_fr


def test_public_rdv_in_english_captures_lang_through_full_lifecycle(portal_app, main_app, env, monkeypatch):
    main_db, portail_db, bucket, emails = env
    d_future = (datetime.now(UTC) + timedelta(days=5)).date()
    while d_future.weekday() >= 5 or (d_future.month, d_future.day) in ((12, 25), (12, 26), (1, 1), (1, 2)):
        d_future += timedelta(days=1)
    slot = mtl_to_utc(datetime(d_future.year, d_future.month, d_future.day, 10, 0))
    _seed_dispo(portail_db, slot)

    enqueued = []
    monkeypatch.setattr(taches, "signaler", lambda ev, iid, batch=None: enqueued.append((ev, iid, batch)))

    web = portal_app.test_client()
    r_page = web.get("/rdv?lang=en")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert '<html lang="en">' in html
    assert "Initial consultation" in html
    assert format_date_en(d_future) in html
    assert "10:00 a.m." in html

    # Validation errors return English JSON
    r_bad = web.post("/api/rdv/demander", json={"type_rdv_cle": "consultation"})
    assert r_bad.status_code == 422
    assert "no longer available" in r_bad.get_json()["erreur"]

    # Valid submission captures langue="en" in quarantine request envelope
    r_ok = web.post("/api/rdv/demander", json={
        "type_rdv_cle": "consultation",
        "slot_debut_utc": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "nom_complet": "Alice Smith",
        "courriel": "alice@example.com",
        "telephone": "514-555-0100",
        "aucune_partie_adverse": True,
        "sujet": "Contract review",
    })
    assert r_ok.status_code == 202
    req_id = enqueued[0][1]
    demande = bucket.get_json(f"submissions/_rdv_demande_{req_id}.json")
    assert demande["langue"] == "en"
    assert demande["type_rdv_libelle"] == "Initial consultation"

    # Task worker processes demand -> creates EN invitation + EN verification email
    with main_app.test_request_context():
        tp._traiter_rdv_demande(req_id, req_id)
    inv = portail_db.peek(f"invitations/{req_id}")
    assert inv["langue"] == "en"
    assert emails[-1][1].startswith("Verification of your appointment request")
    assert "lang=en" in emails[-1][2]


def test_legacy_reglages_read_projects_en_defaults_and_save_requires_en_fields(main_app, env):
    main_db, _portail_db, _bucket, _emails = env
    # Legacy document without libelle_en / ordre_du_jour_en
    legacy = m_rv.default_reglages()
    for item in legacy["types_rdv"]:
        item.pop("libelle_en", None)
        item.pop("ordre_du_jour_en", None)
    main_db.seed(f"{m_rv.COLLECTION}/{m_rv.DOC_ID}", legacy)

    loaded, prov = m_rv.get_rendez_vous_reglages_state()
    assert prov == "store"
    assert loaded["types_rdv"][0]["libelle_en"] == "Initial Consultation"
    assert "Preliminary check" in loaded["types_rdv"][0]["ordre_du_jour_en"]

    # Attempting to save without EN fields refuses cleanly
    mc = main_app.test_client()
    _login_main(mc)
    form = {
        "battement_minutes": "15",
        "delai_minimum_heures": "24",
        "horizon_jours": "60",
        "preavis_modification_heures": "24",
        "type_0_cle": "custom",
        "type_0_libelle": "Consultation spéciale",
        "type_0_libelle_en": "",
        "type_0_hearing_type": "consultation",
        "type_0_duree_minutes": "30",
        "type_0_ordre_du_jour": "1. Intro",
        "type_0_ordre_du_jour_en": "",
    }
    for d in ("lundi", "mardi", "mercredi", "jeudi", "vendredi"):
        form[f"plage_{d}_actif"] = "on"
        form[f"plage_{d}_matin_debut"] = "09:00"
        form[f"plage_{d}_matin_fin"] = "12:00"
        form[f"plage_{d}_apres_midi_debut"] = "13:30"
        form[f"plage_{d}_apres_midi_fin"] = "16:30"
    r_save = mc.post("/parametres/rendez-vous/enregistrer", data=form)
    assert r_save.status_code == 200
    assert "anglais est requis" in r_save.get_data(as_text=True)


def test_copilot_review_regressions_tab_lang_bulk_custom_legacy_agenda_and_fail_closed(
    portal_app, main_app, env, monkeypatch
):
    main_db, portail_db, bucket, _emails = env
    now = datetime.now(UTC)

    # 1. X-Portail-Lang binds API finalization to the tab's rendered language even when cookie changed
    assert "'X-Portail-Lang': document.documentElement.lang || 'fr'" in portal_app.test_client().get("/entree").get_data(as_text=True)
    portail_db.seed("invitations/inv-tab", {
        "id": "inv-tab", "type": "intake", "email": "tab@ex.com",
        "display_label": "Ouverture de dossier", "langue": "fr",
        "statut": "envoyée", "expires_at": now + timedelta(days=5),
    })
    web = portal_app.test_client()
    _portal_session(web, "inv-tab", "tab@ex.com")
    assert '<html lang="en">' in web.get("/ouverture?lang=en").get_data(as_text=True)
    r_tab_fin = web.post(
        "/api/intake/finaliser",
        headers={"X-Portail-Lang": "fr"},
        json={
            "nature": "physique",
            "nom": "Lavoie",
            "occupation": "salarie",
            "telephone": "514-555-0123",
            "langue": "fr",
            "consentement": True,
        },
    )
    assert r_tab_fin.status_code == 200
    env_keys = [k for k in bucket._blobs if k.startswith("submissions/inv-tab/") and k.endswith("/envelope.json")]
    assert len(env_keys) == 1
    assert bucket.get_json(env_keys[0])["consentement"]["langue_texte"] == "fr"

    # 2. Legacy type customized in French must NOT project stock English defaults
    custom_legacy = m_rv.default_reglages()
    custom_legacy["types_rdv"][0] = {
        "cle": "consultation",
        "libelle": "Consultation spécialisée sur mesure",
        "hearing_type": "consultation",
        "duree_minutes": 45,
        "public": True,
        "ordre_du_jour": "1. Analyse sur mesure (45 min)",
    }
    main_db.seed(f"{m_rv.COLLECTION}/{m_rv.DOC_ID}", custom_legacy)
    proj, _prov = m_rv.get_rendez_vous_reglages_state()
    assert proj["types_rdv"][0]["libelle_en"] == ""
    assert proj["types_rdv"][0]["ordre_du_jour_en"] == ""
    assert default_agenda_for_hearing_type(proj, "consultation", lang="en") == "1. Analyse sur mesure (45 min)"

    # Restore stock settings for agenda-swap test below
    main_db.seed(f"{m_rv.COLLECTION}/{m_rv.DOC_ID}", m_rv.default_reglages())

    # 3. Unresolved/None co-client fails closed & /reception/inviter uses bulk read instead of N+1
    assert client_lang.resolve_parties_client_language([{"language": "en"}, None]) == ""
    main_db.seed("parties/p-b1", {"id": "p-b1", "type": "individual", "first_name": "A", "last_name": "B", "email": "ab@ex.com", "language": "en"})
    main_db.seed("parties/p-b2", {"id": "p-b2", "type": "individual", "first_name": "C", "last_name": "D", "email": "cd@ex.com", "language": "fr"})
    main_db.seed("dossiers/d-bulk-1", {"id": "d-bulk-1", "file_number": "2026-B1", "title": "B1", "status": "actif", "client_ids": ["p-b1"]})
    main_db.seed("dossiers/d-bulk-2", {"id": "d-bulk-2", "file_number": "2026-B2", "title": "B2", "status": "actif", "client_ids": ["p-b1", "p-b2"]})

    bulk_calls = []
    orig_bulk = rc.get_parties_bulk
    monkeypatch.setattr(rc, "get_parties_bulk", lambda ids: bulk_calls.append(list(ids)) or orig_bulk(ids))
    orig_get = rc.get_partie
    per_item_reads = []
    monkeypatch.setattr(rc, "get_partie", lambda pid: per_item_reads.append(pid) or orig_get(pid))

    mc = main_app.test_client()
    _login_main(mc)
    assert mc.get("/reception/inviter").status_code == 200
    assert len(bulk_calls) == 1
    assert set(bulk_calls[0]) >= {"p-b1", "p-b2"}
    assert [pid for pid in per_item_reads if pid] == []

    # 4 & 5. Confirming FR portal request in EN swaps untouched FR default agenda, preserves custom agenda,
    # syncs invitation langue to EN, and keeps subsequent portal Teams cancellations in EN
    slot_a = (now + timedelta(days=10)).replace(microsecond=0)
    fr_default_agenda = default_agenda_for_hearing_type(m_rv.default_reglages(), "consultation", lang="fr")
    en_default_agenda = default_agenda_for_hearing_type(m_rv.default_reglages(), "consultation", lang="en")
    portail_db.seed("invitations/inv-swap", {
        "id": "inv-swap", "type": "rdv", "email": "swap@ex.com",
        "display_label": "Consultation", "langue": "fr",
        "statut": "envoyée", "etat_rdv": "a_confirmer",
        "hearing_id": "h-swap", "preavis_modification_heures": 24,
        "expires_at": now + timedelta(days=30),
        "slot_debut_utc": slot_a, "slot_fin_utc": slot_a + timedelta(minutes=30),
    })
    main_db.seed("hearings/h-swap", {
        "id": "h-swap", "title": "Consultation", "hearing_type": "consultation",
        "status": "confirmée", "source": "portail", "confirmation": "à_confirmer",
        "start_datetime": slot_a, "end_datetime": slot_a + timedelta(minutes=30),
        "all_day": False, "client_email": "swap@ex.com", "client_nom": "Swap Client",
        "client_language": "fr", "teams_agenda": fr_default_agenda,
        "portail_invitation_id": "inv-swap", "vevent_uid": "v-swap", "etag": "e-swap", "dossier_id": "",
    })
    teams_created = []
    monkeypatch.setattr(
        rendez_vous.graph_teams,
        "creer_reunion_teams",
        lambda **kw: teams_created.append(kw) or {
            "graph_event_id": "EVT-SWAP",
            "graph_ical_uid": "UID-SWAP",
            "join_url": "https://teams.microsoft.com/l/meetup-join/swap",
            "online_meeting_id": "OM-SWAP",
            "options_appliquees": True,
        },
    )
    w_swap, errs_swap, _rep = rendez_vous.confirmer(
        "h-swap", lier_partie=False, expected_etag="e-swap", teams_agenda=fr_default_agenda, language="en"
    )
    assert errs_swap == [] and w_swap is not None
    assert teams_created[0]["lang"] == "en"
    assert teams_created[0]["ordre_du_jour"] == en_default_agenda
    assert portail_db.peek("invitations/inv-swap")["langue"] == "en"

    teams_cancelled = []
    monkeypatch.setattr(
        tp.graph_teams,
        "annuler_reunion_teams",
        lambda gid, motif="", lang="fr": teams_cancelled.append((gid, lang, motif)),
    )
    with main_app.test_request_context():
        tp._traiter_rdv_annuler("inv-swap", "batch-swap")
    assert teams_cancelled and teams_cancelled[0][0] == "EVT-SWAP" and teams_cancelled[0][1] == "en"

    # Custom lawyer agenda is preserved even when switching language to EN
    main_db.seed("hearings/h-custom-ag", {
        "id": "h-custom-ag", "title": "Consultation", "hearing_type": "consultation",
        "status": "confirmée", "source": "portail", "confirmation": "à_confirmer",
        "start_datetime": slot_a + timedelta(days=1), "end_datetime": slot_a + timedelta(days=1, minutes=30),
        "all_day": False, "client_email": "customag@ex.com", "client_nom": "Custom Client",
        "client_language": "fr", "teams_agenda": fr_default_agenda,
        "vevent_uid": "v-cag", "etag": "e-cag", "dossier_id": "",
    })
    _w_cag, errs_cag, _ = rendez_vous.confirmer(
        "h-custom-ag", lier_partie=False, expected_etag="e-cag",
        teams_agenda="1. Custom lawyer note", language="en",
    )
    assert errs_cag == []
    assert teams_created[-1]["ordre_du_jour"] == "1. Custom lawyer note"

    # 6. Refusal without explicit language fails closed when contact index read fails
    main_db.seed("hearings/h-fail-contacts", {
        "id": "h-fail-contacts", "title": "Bookings", "hearing_type": "consultation",
        "status": "confirmée", "source": "bookings", "confirmation": "à_confirmer",
        "start_datetime": slot_a, "end_datetime": slot_a + timedelta(hours=1),
        "all_day": False, "graph_event_id": "EVT-FAIL",
        "client_email": "en-client@ex.com", "client_nom": "EN Client",
        "vevent_uid": "v-fail", "etag": "e-fail", "dossier_id": "",
    })
    graph_refuse_spy = mock.Mock()
    monkeypatch.setattr(rendez_vous.graph_calendrier, "annuler_reservation", graph_refuse_spy)
    monkeypatch.setattr(
        rendez_vous.partie_model,
        "index_by_email_strict",
        mock.Mock(side_effect=RuntimeError("firestore down")),
    )
    from mcp.tools import ToolArgumentError
    with pytest.raises(ToolArgumentError, match="Impossible de vérifier"):
        handlers.decide_rendez_vous({
            "hearing_id": "h-fail-contacts",
            "action": "refuser",
            "expected_etag": "e-fail",
            "idempotency_key": "idem-fail-contacts",
        })
    graph_refuse_spy.assert_not_called()
    assert main_db.peek("hearings/h-fail-contacts")["confirmation"] == "à_confirmer"
