"""Routes « Paramètres » et cadre de la page de sécurité : routage, CSRF,
nonces CSP, journal d'erreurs borné par la forme et couverture d'onglets dérivée."""

import io
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

_ATHENA = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ATHENA)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import routes.auth_routes as ra
    import routes.settings as rs
    from models import settings as S

from flask import Flask  # noqa: E402

from security import init_security  # noqa: E402


def _app(require_mfa=True, ratelimit=False, csrf_on=False):
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.config["REQUIRE_MFA"] = require_mfa
    app.config["AUTHORIZED_USER_EMAIL"] = "test@example.com"
    app.config["RATELIMIT_ENABLED"] = ratelimit
    # CSRF disabled by default; dedicated tests enable it to verify blueprint enforcement.
    app.config["WTF_CSRF_ENABLED"] = csrf_on
    init_security(app)
    app.jinja_env.globals["ms"] = _ms
    # Provide firebase_api_key global required unconditionally by |tojson.
    app.jinja_env.globals["firebase_api_key"] = "clef-test"
    app.jinja_env.globals["firebase_project_id"] = "test-project"
    app.jinja_env.globals["firebase_app_id"] = "1:2:web:3"
    app.register_blueprint(rs.settings_bp)
    app.register_blueprint(ra.auth_bp)
    return app


@pytest.fixture()
def web():
    app = _app()
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


@pytest.fixture()
def anon():
    return _app().test_client()


@pytest.fixture(autouse=True)
def _no_firestore(monkeypatch):
    monkeypatch.setattr(S, "_read_raw", lambda: None, raising=True)


def test_anonymous_is_redirected_with_next(anon):
    r = anon.get("/parametres/")
    assert r.status_code == 302
    assert "/auth/login" in r.headers["Location"]
    assert "next=/parametres/" in r.headers["Location"]


def test_anonymous_cannot_reach_securite(anon):
    assert anon.get("/parametres/securite").status_code == 302


def test_the_profile_page_renders(web):
    r = web.get("/parametres/")
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "Profil du cabinet" in body
    assert 'name="nom"' in body
    assert 'name="telecopieur"' in body
    assert 'name="gst_number"' in body
    assert "portail.yaml" in body


def test_the_security_page_renders(web):
    r = web.get("/parametres/securite")
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "Vérification en deux étapes" in body
    assert "REQUIRE_MFA" in body
    assert "Console Firebase" in body


@pytest.mark.parametrize("valeur,attendu", [(True, "true"), (False, "false")])
def test_require_mfa_round_trips_as_a_json_boolean(valeur, attendu):
    app = _app(require_mfa=valeur)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    body = client.get("/parametres/securite").data.decode("utf-8")
    assert f"var athenaRequireMfa = {attendu};" in body


def test_the_session_uid_is_rendered(web):
    body = web.get("/parametres/securite").data.decode("utf-8")
    assert 'var athenaUid = "u1";' in body


def test_every_inline_script_carries_the_csp_nonce(web):
    r = web.get("/parametres/securite")
    csp = r.headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    body = r.data.decode("utf-8")
    # Case-insensitive attribute scan catches <SCRIPT> and data-src bypasses (CodeQL py/bad-tag-filter).
    blocs = list(re.finditer(r"<script\b([^>]*)>", body, re.IGNORECASE))
    assert blocs, "aucun bloc <script> lu — le balayage ne prouve rien"
    for tag in blocs:
        attrs = tag.group(1)
        if (re.search(r"\ssrc\s*=", attrs, re.IGNORECASE)
                or re.search(r'\stype\s*=\s*"application/json"', attrs,
                             re.IGNORECASE)):
            continue
        assert f'nonce="{nonce}"' in attrs, f"bloc inline sans nonce : {attrs[:80]}"


def test_the_page_has_no_inline_event_handler(web):
    body = web.get("/parametres/securite").data.decode("utf-8")
    assert not re.search(r"\son[a-z]+=\"", body)


def test_the_security_page_carries_no_htmx_attribute(web):
    """/parametres/ n'est pas exempté d'App Check et doit rester sans attribut hx-*."""
    body = web.get("/parametres/securite").data.decode("utf-8")
    for verbe in ("hx-post", "hx-get", "hx-put", "hx-delete", "hx-patch",
                  "hx-trigger", "hx-target", "hx-include", "hx-swap",
                  "hx-vals", "hx-boost"):
        assert verbe not in body, verbe


def test_one_recaptcha_container_outside_every_x_show(web):
    """Le conteneur reCAPTCHA invisible doit rester hors de tout x-show (display:none)."""
    body = web.get("/parametres/securite").data.decode("utf-8")
    assert body.count('id="parametres-recaptcha"') == 1
    assert (body.index('id="parametres-recaptcha"')
            > body.index("Si vous n'arrivez plus à vous connecter"))


def test_the_page_declares_no_const_auth(web):
    body = web.get("/parametres/securite").data.decode("utf-8")
    assert not re.search(r"\bconst\s+auth\s*=", body)
    assert "var athenaAuth = null;" in body


@pytest.mark.parametrize("chemin", ["/auth/mfa-setup", "/auth/mfa-manage"])
def test_the_mfa_urls_redirect_to_the_settings_page(web, chemin):
    r = web.get(chemin)
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/parametres/securite")


@pytest.mark.parametrize("chemin", ["/auth/mfa-setup", "/auth/mfa-manage"])
def test_the_mfa_urls_still_require_a_session(anon, chemin):
    r = anon.get(chemin)
    assert r.status_code == 302
    assert "/auth/login" in r.headers["Location"]


def test_a_refusal_re_renders_at_200_with_the_submitted_values(web, monkeypatch):
    r = web.post("/parametres/cabinet", data={
        "nom": "", "organisation": "Cabinet Test",
        "telephone": "", "telecopieur": "", "courriel": "",
        "address_street": "", "address_unit": "", "address_city": "",
        "address_province": "", "address_postal_code": "", "address_country": "",
        "gst_number": "", "qst_number": "",
    })
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "Le nom du juriste est requis." in body
    assert "Cabinet Test" in body


def test_a_successful_save_redirects(web, monkeypatch):
    monkeypatch.setattr(rs, "update_cabinet", lambda data: ({**data}, []))
    r = web.post("/parametres/cabinet", data={"nom": "Me X"})
    assert r.status_code == 302
    assert "ok=1" in r.headers["Location"]


def test_the_form_posts_exactly_the_declared_field_set(web):
    body = web.get("/parametres/").data.decode("utf-8")
    noms = set(re.findall(r'<input[^>]*\sname="([^"]+)"', body))
    noms.discard("csrf_token")
    noms.discard("username")            # autocomplete decoy, not submitted
    assert noms == set(rs._FORM_FIELDS)


def test_the_journal_refuses_a_post_without_csrf():
    app = _app(csrf_on=True)
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    r = client.post("/parametres/securite/journal", data={"event": "password_changed"})
    assert r.status_code == 400


def test_the_journal_requires_a_session(anon):
    r = anon.post("/parametres/securite/journal", data={"event": "password_changed"})
    assert r.status_code == 302


def test_the_journal_accepts_an_allowlisted_event(web):
    r = web.post("/parametres/securite/journal", data={"event": "mfa_enrolled"})
    assert r.status_code == 204


def test_the_journal_logs_the_servers_name_for_the_posted_key(web, caplog):
    """La clé soumise indexe une table fermée côté serveur (CodeQL py/log-injection)."""
    import logging

    assert set(rs._JOURNAL_EVENTS) == set(rs._EVENEMENTS_JOURNAL)
    assert all(k == v for k, v in rs._JOURNAL_EVENTS.items())
    with caplog.at_level(logging.INFO, logger="pallas.auth"):
        r = web.post("/parametres/securite/journal",
                     data={"event": "  password_changed\n"})
    assert r.status_code == 204
    (rec,) = [x for x in caplog.records if x.name == "pallas.auth"]
    assert rec.getMessage() == "password_changed"
    assert rec.json_fields["event"] == "password_changed"


def test_the_journal_refuses_an_unknown_event_and_logs_nothing(web, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="pallas.auth"):
        r = web.post(
            "/parametres/securite/journal",
            data={"event": "arbitraire", "factor_count": "1"},
        )
    assert r.status_code == 400
    assert not [rec for rec in caplog.records if rec.name == "pallas.auth"]


def test_the_journal_clamps_the_factor_count(web, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="pallas.auth"):
        web.post(
            "/parametres/securite/journal",
            data={"event": "mfa_unenrolled", "factor_count": "99"},
        )
    rec = [r for r in caplog.records if r.name == "pallas.auth"][-1]
    assert rec.json_fields["factor_count_client"] == 10


def test_the_journal_ignores_unknown_fields_entirely(web, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="pallas.auth"):
        web.post("/parametres/securite/journal", data={
            "event": "password_changed",
            "phone": "+15145550000",
            "note": "texte libre",
        })
    rec = [r for r in caplog.records if r.name == "pallas.auth"][-1]
    assert set(rec.json_fields) == {"event", "outcome"}



def test_the_journal_accepts_the_enrolment_failure_event(web):
    r = web.post(
        "/parametres/securite/journal", data={"event": "mfa_enroll_failed"}
    )
    assert r.status_code == 204


def test_a_failed_event_is_logged_as_a_FAILURE_not_a_success(web, caplog):
    import logging

    echecs = [e for e in rs._EVENEMENTS_JOURNAL if e.endswith("_failed")]
    assert echecs, "le vocabulaire ne porte plus aucun échec — dérive"
    for evenement in sorted(echecs):
        with caplog.at_level(logging.INFO, logger="pallas.auth"):
            caplog.clear()
            web.post("/parametres/securite/journal", data={"event": evenement})
        rec = [r for r in caplog.records if r.name == "pallas.auth"][-1]
        assert rec.json_fields["outcome"] == "failure", evenement


def test_the_journal_records_a_wellformed_firebase_error_code(web, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="pallas.auth"):
        web.post("/parametres/securite/journal", data={
            "event": "mfa_enroll_failed",
            "error_code": "auth/unsupported-first-factor",
        })
    rec = [r for r in caplog.records if r.name == "pallas.auth"][-1]
    assert rec.json_fields["error_code_client"] == "auth/unsupported-first-factor"


def test_the_journal_DROPS_a_malformed_error_code(web, caplog):
    import logging
    hostiles = [
        "<script>alert(1)</script>",
        "auth/" + ("a" * 200),
        "AUTH/MAJUSCULES",
        "auth/",
        "texte libre sans préfixe",
        "auth/ok" + chr(10) + "auth/injection",
        "x" * 5000,
        "auth/ok; DROP TABLE",
    ]
    for mauvais in hostiles:
        with caplog.at_level(logging.INFO, logger="pallas.auth"):
            caplog.clear()
            r = web.post("/parametres/securite/journal", data={
                "event": "mfa_enroll_failed", "error_code": mauvais,
            })
        assert r.status_code == 204, mauvais
        rec = [x for x in caplog.records if x.name == "pallas.auth"][-1]
        assert "error_code_client" not in rec.json_fields, mauvais[:40]


def test_the_error_code_pattern_stays_LINEAR(web):
    """Le motif de code d'erreur reste linéaire (ancre double, sans '.', ni DOTALL, CWE-1333)."""

    assert "." not in rs._CODE_ERREUR_RE.pattern
    assert not rs._CODE_ERREUR_RE.flags & 16  # re.DOTALL
    assert rs._CODE_ERREUR_RE.pattern.startswith("^")
    assert rs._CODE_ERREUR_RE.pattern.endswith("$")
    assert "{1,48}" in rs._CODE_ERREUR_RE.pattern


def test_the_security_page_NAMES_a_code_it_does_not_recognise(web):
    html = web.get("/parametres/securite").get_data(as_text=True)
    assert "return t[code] || defaut" not in html, (
        "le repli jette le code au lieu de le nommer"
    )
    assert "(code : ' + code + ')" in html
    assert "console.error" in html, (
        "aucun console.error — l'objet d'erreur complet reste inaccessible"
    )
    assert "mfa_enroll_failed" in html, (
        "l'échec d'inscription ne se journalise pas côté serveur"
    )


def test_the_nav_points_at_parametres_on_both_surfaces():
    import io
    src = io.open(
        os.path.join(_ATHENA, "templates", "base.html"), encoding="utf-8"
    ).read()
    assert src.count('href="/parametres"') == 2
    assert "mfa-manage" not in src
    assert "ms('settings', 20)" in src


from utils.deployment_report import FAIL, OK, WARN, Report  # noqa: E402
from utils import config_checks as _cc  # noqa: E402


def _rapport(op_level=OK, fork_rows=0, detail=None):
    rpt = Report()
    rpt.section(_cc.SECTION_ENV)
    rpt.emit(op_level, "une ligne opérationnelle", **(detail or {}))
    rpt.section(_cc.SECTION_FORK)
    for i in range(fork_rows):
        rpt.emit(WARN, f"athena/app.yaml: still contains the owner's thing {i}")
    return rpt


def test_anonymous_cannot_reach_configuration(anon):
    r = anon.get("/parametres/configuration")
    assert r.status_code == 302
    assert "/auth/login" in r.headers["Location"]


def test_the_configuration_page_renders(web):
    r = web.get("/parametres/configuration")
    assert r.status_code == 200
    body = r.data.decode("utf-8")
    assert "Amorçage et contrôles fail-open" in body
    assert "Hygiène de fork" in body


def test_the_configuration_page_is_get_only():
    app = _app()
    regles = [r for r in app.url_map.iter_rules()
              if r.rule == "/parametres/configuration"]
    assert len(regles) == 1
    assert regles[0].methods <= {"GET", "HEAD", "OPTIONS"}


def test_the_configuration_page_carries_no_htmx_and_no_script():
    """Vérifié sur la source (hors base.html) : /parametres/configuration reste sans htmx ni script."""
    brut = io.open(
        os.path.join(_ATHENA, "templates", "settings", "configuration.html"),
        encoding="utf-8",
    ).read()
    # Strip Jinja comments without regex so prose mentions do not trigger.
    source = "".join(
        bloc.split("#}", 1)[-1] if i else bloc
        for i, bloc in enumerate(brut.split("{#"))
    )
    assert "hx-" not in source
    assert "<script" not in source


def test_the_badge_ignores_fork_hygiene(web, monkeypatch):
    """Le badge d'alerte ignore la section d'hygiène de fork (repliée par défaut)."""
    monkeypatch.setattr(
        rs.config_checks, "run_all",
        lambda *a, **k: _rapport(op_level=OK, fork_rows=25),
    )
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "Configuration opérationnelle saine" in body
    assert "Hygiène de fork" in body
    assert "25 valeurs du propriétaire" in body


def test_an_operational_warning_does_reach_the_badge(web, monkeypatch):
    monkeypatch.setattr(
        rs.config_checks, "run_all",
        lambda *a, **k: _rapport(op_level=WARN, fork_rows=25),
    )
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "une ligne opérationnelle" in body
    assert "demandent votre lecture" in body
    assert "Configuration opérationnelle saine" not in body


def test_an_operational_failure_reaches_the_badge(web, monkeypatch):
    monkeypatch.setattr(
        rs.config_checks, "run_all",
        lambda *a, **k: _rapport(op_level=FAIL, fork_rows=0),
    )
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "une ligne opérationnelle" in body
    assert "Au moins un point bloquant" in body


def test_the_fork_section_is_collapsed(web):
    body = web.get("/parametres/configuration").data.decode("utf-8")
    i = body.index("Hygiène de fork")
    assert "<details>" in body[i:]


def test_no_row_detail_is_dumped_into_the_page(web, monkeypatch):
    """Le gabarit ne rend que detail_fr et version, jamais le dictionnaire brut."""
    monkeypatch.setattr(
        rs.config_checks, "run_all",
        lambda *a, **k: _rapport(detail={"secret_value": "SENTINELLE-XYZ",
                                         "version": "7"}),
    )
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "SENTINELLE-XYZ" not in body
    assert "version 7" in body


def test_the_page_states_what_it_cannot_see(web):
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "Ce que cette page ne peut pas voir" in body
    assert "Cloudflare" in body
    assert "origin_secret_disabled" in body


def _rapport_secret(secret_id="cf-origin-secret"):
    rpt = Report()
    rpt.section(_cc.SECTION_SECRETS)
    rpt.emit(OK, "une ligne de secret", secret_id=secret_id, version="12")
    return rpt


def test_a_secret_row_carries_its_recipe(web, monkeypatch):
    monkeypatch.setattr(rs.config_checks, "run_all",
                        lambda *a, **k: _rapport_secret())
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "une ligne de secret" in body, "la ligne fabriquée doit paraître"
    assert "Écrire une nouvelle version de ce secret" in body
    assert "gcloud secrets versions add cf-origin-secret" in body
    assert "bash seulement" in body
    assert "Cloud Shell" in body


def test_a_row_whose_secret_id_is_UNKNOWN_renders_no_recipe(web, monkeypatch):
    """Une clé secret_id inconnue ne rend aucune commande shell."""
    monkeypatch.setattr(
        rs.config_checks, "run_all",
        lambda *a, **k: _rapport_secret("cf-origin-secret; rm -rf /"),
    )
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "une ligne de secret" in body
    assert "Écrire une nouvelle version" not in body
    assert "rm -rf" not in body


def test_a_row_with_no_secret_id_renders_no_recipe(web, monkeypatch):
    monkeypatch.setattr(rs.config_checks, "run_all",
                        lambda *a, **k: _rapport(op_level=OK))
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "Écrire une nouvelle version" not in body


def test_the_recipe_is_inert_text(web, monkeypatch):
    """Aucun |safe : les commandes sont échappées dans un <textarea> en lecture seule."""
    brut = io.open(
        os.path.join(_ATHENA, "templates", "settings", "configuration.html"),
        encoding="utf-8",
    ).read()
    # Strip Jinja comments so prose mentions of |safe do not trigger.
    source = "".join(
        bloc.split("#}", 1)[-1] if i else bloc
        for i, bloc in enumerate(brut.split("{#"))
    )
    assert "|safe" not in source and "| safe" not in source

    monkeypatch.setattr(rs.config_checks, "run_all",
                        lambda *a, **k: _rapport_secret())
    body = web.get("/parametres/configuration").data.decode("utf-8")
    debut = body.index("gcloud secrets versions add")
    fragment = body[debut - 400:debut + 200]
    assert "<textarea readonly" in fragment


def test_the_page_says_a_new_version_needs_a_redeploy(web, monkeypatch):
    """Indique qu'une nouvelle version de secret exige un redéploiement pour activer config.py."""
    monkeypatch.setattr(rs.config_checks, "run_all",
                        lambda *a, **k: _rapport_secret())
    body = web.get("/parametres/configuration").data.decode("utf-8")
    assert "prochain" in body and "déploiement" in body


def _onglets_declares() -> tuple[list, list]:
    """Extraire les endpoints et libellés d'onglets avec des motifs linéaires (CWE-1333)."""
    brut = io.open(
        os.path.join(_ATHENA, "templates", "settings", "_onglets.html"),
        encoding="utf-8",
    ).read()
    endpoints = re.findall(r"url_for\('settings\.([a-z_]+)'\)", brut)
    libelles = [t.strip() for t in re.findall(r">\s*([^<>]+?)\s*</a>", brut)]
    return endpoints, libelles


def test_every_settings_page_carries_every_tab():
    """Dériver les pages depuis url_map et les libellés depuis le gabarit d'onglets."""
    app = _app()
    endpoints, libelles = _onglets_declares()
    assert endpoints and libelles and len(endpoints) == len(libelles)

    pages = {
        r.endpoint.split(".", 1)[1]: r.rule
        for r in app.url_map.iter_rules()
        if r.endpoint.startswith("settings.")
        and r.methods <= {"GET", "HEAD", "OPTIONS"}
    }
    assert pages, "aucune page de Paramètres ?"

    assert set(endpoints) <= set(pages), set(endpoints) - set(pages)
    assert set(pages) == set(endpoints), set(pages) - set(endpoints)

    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = "u1"
        s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    for endpoint, rule in sorted(pages.items()):
        body = client.get(rule).data.decode("utf-8")
        for libelle in libelles:
            assert libelle in body, f"{rule} manque l'onglet « {libelle} »"
