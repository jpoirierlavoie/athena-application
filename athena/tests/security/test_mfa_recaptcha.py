# -*- coding: utf-8 -*-
"""Vérifie que les pages à reCAPTCHA invisible remplacent le nœud conteneur avant
chaque rendu (un conteneur réutilisé lève une Error sans .code au second envoi)."""

import io
import os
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

from flask import Flask  # noqa: E402

from security import init_security  # noqa: E402


# (label, url, template, builder_header, container_id)
PAGES = [
    (
        "securite",
        "/parametres/securite",
        "templates/settings/securite.html",
        "reinitRecaptcha()",
        "parametres-recaptcha",
    ),
    (
        "connexion",
        "/auth/login",
        "templates/auth/login.html",
        "initRecaptcha()",
        "mfa-recaptcha-container",
    ),
]

_IDS = [p[0] for p in PAGES]


def _app():
    from utils.icons import ms as _ms

    app = Flask(__name__, template_folder=os.path.join(_ATHENA, "templates"))
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TESTING"] = True
    app.config["REQUIRE_MFA"] = True
    app.config["AUTHORIZED_USER_EMAIL"] = "test@example.com"
    app.config["RATELIMIT_ENABLED"] = False
    app.config["WTF_CSRF_ENABLED"] = False
    # Template renders RECAPTCHA_ENTERPRISE_SITE_KEY|tojson unconditionally.
    app.config["RECAPTCHA_ENTERPRISE_SITE_KEY"] = ""
    init_security(app)
    app.jinja_env.globals["ms"] = _ms
    app.jinja_env.globals["firebase_api_key"] = "clef-test"
    app.jinja_env.globals["firebase_project_id"] = "test-project"
    app.jinja_env.globals["firebase_app_id"] = "1:2:web:3"
    app.register_blueprint(rs.settings_bp)
    app.register_blueprint(ra.auth_bp)
    return app


def _page(url: str) -> str:
    """Requête anonyme : une session valide redirige vers le tableau de bord."""
    client = _app().test_client()
    if url.startswith("/parametres/"):
        with client.session_transaction() as s:
            s["user_id"] = "u1"
            s["expires_at"] = datetime.now(timezone.utc) + timedelta(hours=1)
    r = client.get(url)
    assert r.status_code == 200, (url, r.status_code)
    return r.get_data(as_text=True)


def _code_de_la_fonction(html: str, entete: str) -> str:
    """Extrait le corps de entete par comptage d'accolades après retrait des commentaires JS."""
    reste = html[html.index(entete):]
    reste = chr(10).join(
        ligne.split("//")[0] for ligne in reste.split(chr(10))
    )
    debut = reste.index("{")
    profondeur = 0
    for k in range(debut, len(reste)):
        if reste[k] == "{":
            profondeur += 1
        elif reste[k] == "}":
            profondeur -= 1
            if profondeur == 0:
                return reste[debut:k + 1]
    raise AssertionError("accolade jamais refermee apres " + entete)


@pytest.mark.parametrize("page,url,gabarit,entete,conteneur", PAGES, ids=_IDS)
def test_the_rebuild_REPLACES_the_container_BEFORE_rendering(
    page, url, gabarit, entete, conteneur
):
    corps = _code_de_la_fonction(_page(url), entete)

    assert "replaceChild" in corps, (
        page + " : le conteneur est REUTILISE. Un reCAPTCHA invisible ne "
        "nettoie pas le sien, donc le second rendu leve une Error sans code."
    )
    assert "createElement('div')" in corps, page

    i_remplace = corps.index("replaceChild")
    i_rendu = corps.index("RecaptchaVerifier")
    assert i_remplace < i_rendu, (
        page + " : le remplacement SUIT la construction — donc le rendu se "
        "fait encore sur le noeud sale, et le noeud neuf est deja obsolete."
    )


@pytest.mark.parametrize("page,url,gabarit,entete,conteneur", PAGES, ids=_IDS)
def test_the_fresh_container_keeps_the_SAME_id(
    page, url, gabarit, entete, conteneur
):
    html = _page(url)
    corps = _code_de_la_fonction(html, entete)

    assert (".id = '" + conteneur + "'") in corps, (
        page + " : le conteneur neuf ne reprend pas l'identifiant "
        + conteneur
    )
    assert html.count('id="' + conteneur + '"') == 1, (
        page + " : le gabarit ne porte pas EXACTEMENT un conteneur "
        + conteneur + " — la resolution se fait par identifiant, donc un "
        "second serait silencieusement ignore."
    )


def test_EVERY_template_constructing_a_verifier_is_pinned_HERE():
    """Vérifie la couverture sur tous les gabarits construisant un vérificateur."""
    portent = set()
    for dossier, _, fichiers in os.walk(os.path.join(_ATHENA, "templates")):
        for fichier in fichiers:
            if not fichier.endswith(".html"):
                continue
            chemin = os.path.join(dossier, fichier)
            if "RecaptchaVerifier" in io.open(chemin, encoding="utf-8").read():
                portent.add(
                    os.path.relpath(chemin, _ATHENA).replace(os.sep, "/")
                )

    attendus = {p[2] for p in PAGES}
    assert portent == attendus, (
        "un gabarit construit un RecaptchaVerifier sans etre epingle ici : "
        + repr(sorted(portent - attendus))
        + " ; ou un gabarit epingle n'en construit plus : "
        + repr(sorted(attendus - portent))
    )
